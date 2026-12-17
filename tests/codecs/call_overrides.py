"""Validator subclasses that override ``__call__``, shared by the encoder tests.

An encoder renders a validator by the Probatio class it is an instance of, which
only holds while that class's ``__call__`` is the one that runs. These build the
same validators from a subclass that brings its own ``__call__`` and from one
that only adds a method, and place them where an encoder meets a validator.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any

from probatio import (
    All,
    Coerce,
    EnsureList,
    In,
    Length,
    Match,
    Maybe,
    Optional,
    Range,
    Schema,
)
from probatio import Any as AnyValidator

if TYPE_CHECKING:
    from collections.abc import Callable


def _accept_everything(_self: object, value: object) -> object:
    """Accept whatever value it is given, whatever its base would say."""
    return value


def overriding(base: type) -> type:
    """Subclass ``base`` with a ``__call__`` of its own that accepts every value."""
    return type(f"Loose{base.__name__}", (base,), {"__call__": _accept_everything})


def extending(base: type) -> type:
    """Subclass ``base`` with a method of its own, leaving ``__call__`` alone."""
    return type(
        f"Extended{base.__name__}", (base,), {"describe": lambda _self: "extended"}
    )


def _hand_to_base(self: Any, value: object) -> object:
    """Hand the value to the base class, so it returns what the base would."""
    return super(type(self), self).__call__(value)


def _box(_self: object, value: object) -> list[object]:
    """Return the value wrapped in a list, whatever it is."""
    return [value]


def delegating(base: type) -> type:
    """Subclass ``base`` with a ``__call__`` of its own that hands on to the base."""
    return type(f"Delegating{base.__name__}", (base,), {"__call__": _hand_to_base})


def boxing(base: type) -> type:
    """Subclass ``base`` with a ``__call__`` of its own that returns ``[value]``."""
    return type(f"Boxing{base.__name__}", (base,), {"__call__": _box})


# An ``All`` hands each part what the part before it returned, so a part after
# an override validates a value nobody can predict.
PIPELINES: dict[str, Callable[[], Any]] = {
    "delegating EnsureList at the head": lambda: Schema(
        All(delegating(EnsureList)(), [int])
    ),
    "delegating EnsureList later": lambda: Schema(
        All(object, delegating(EnsureList)(), [int])
    ),
    "boxing Range at the head": lambda: Schema(All(boxing(Range)(min=0), [int])),
    "boxing Range later": lambda: Schema(All(str, boxing(Range)(min=0), [str])),
}


# Each base class, with how to build one of it (or of a subclass of it).
BASES: dict[str, tuple[type, Callable[[type], Any]]] = {
    "Range": (Range, lambda cls: cls(min=5, max=9)),
    "Any": (AnyValidator, lambda cls: cls("b", "c")),
    "All": (All, lambda cls: cls(int, Range(min=5))),
    "In": (In, lambda cls: cls(["b", "c"])),
    "Length": (Length, lambda cls: cls(min=2, max=3)),
    "Match": (Match, lambda cls: cls("^b")),
    "Coerce": (Coerce, lambda cls: cls(int)),
    "Maybe": (Maybe, lambda cls: cls(int)),
    "EnsureList": (EnsureList, lambda cls: cls()),
    "Schema": (Schema, lambda cls: cls({"a": int})),
}

# Where a validator stands: the document root, a value, an element, a branch,
# and a mapping key, the one place a validator matches a name.
PLACEMENTS: dict[str, Callable[[Any], Any]] = {
    "document root": lambda node: node,
    "mapping value": lambda node: Schema({"k": node}),
    "list element": lambda node: Schema([node]),
    "inside Any": lambda node: Schema({"k": AnyValidator(node, None)}),
    "inside All": lambda node: Schema({"k": All(node)}),
    "mapping key": lambda node: Schema({Optional(node): str}),
}


def build(base: str, subclass: Callable[[type], type] | None = None) -> Any:
    """Build the named validator, from ``subclass(base)`` when one is given."""
    cls, factory = BASES[base]
    return factory(cls if subclass is None else subclass(cls))


def _hashable(base: str) -> bool:
    """Whether the validator can stand as a mapping key."""
    try:
        hash(build(base))
    except TypeError:
        return False
    return True


VALUE_CASES = [
    (base, placement)
    for base, placement in itertools.product(BASES, PLACEMENTS)
    if placement != "mapping key"
]
KEY_CASES = [(base, "mapping key") for base in BASES if _hashable(base)]
CASES = VALUE_CASES + KEY_CASES


# JSON values the documents are checked against: every JSON type, the names the
# validators list and some they do not, and objects keyed by both.
VALUES: list[object] = [
    None,
    True,
    0,
    1,
    5,
    7,
    10,
    2.5,
    "",
    "a",
    "b",
    "bb",
    "bcd",
    "z",
    [],
    -1,
    [1],
    [[1]],
    ["b"],
    [1, "a"],
    {},
    {"a": 1},
    {"k": 1},
    {"k": "b"},
    {"k": None},
    {"k": "zz"},
    {"b": "x"},
    {"z": "x"},
    {"z": 1},
]
