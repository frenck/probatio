"""Static typing regressions: correct programs must type-check clean.

``just typecheck`` runs mypy and ty over this file next to the package, so an
``assert_type`` that stops holding fails the gate. At runtime ``assert_type`` only
returns its argument, so pytest runs the same code and checks the values agree.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Self, assert_type, get_type_hints

import pytest

import probatio
from probatio import (
    UNDEFINED,
    All,
    Capitalize,
    Clamp,
    ExactSequence,
    HexColor,
    In,
    Length,
    Lower,
    Match,
    NotIn,
    Optional,
    Range,
    Replace,
    Schema,
    SomeOf,
    Strip,
    Title,
    Unordered,
    Upper,
)
from probatio.markers import Undefined


class _CustomSchema(Schema):
    """A Schema subclass, to check the methods that return ``type(self)``."""


def test_version_is_typed_as_a_string() -> None:
    """``probatio.__version__`` is a ``str`` to type checkers, not ``object``."""
    version = assert_type(probatio.__version__, str)

    assert isinstance(version, str)


def test_extend_keeps_the_subclass_type() -> None:
    """``extend`` on a Schema subclass is typed, and built, as that subclass."""
    extended = assert_type(_CustomSchema({"a": int}).extend({"b": str}), _CustomSchema)

    assert type(extended) is _CustomSchema


def test_compile_keeps_the_subclass_type() -> None:
    """``compile`` on a Schema subclass is typed as that subclass."""
    compiled = assert_type(_CustomSchema({"a": int}).compile(), _CustomSchema)

    assert type(compiled) is _CustomSchema


def test_infer_keeps_the_subclass_type() -> None:
    """``infer`` on a Schema subclass is typed, and built, as that subclass."""
    inferred = assert_type(_CustomSchema.infer({"a": 1}), _CustomSchema)

    assert type(inferred) is _CustomSchema


def test_undefined_can_be_called_without_arguments() -> None:
    """A bare ``Undefined()`` type-checks, as voluptuous code may call it."""
    assert isinstance(assert_type(Undefined(), Undefined), Undefined)


def test_a_default_narrows_to_its_factory_past_an_undefined_check() -> None:
    """``default is not UNDEFINED`` narrows a marker default to a callable."""
    marker = Optional("a", default=1)

    assert marker.default is not UNDEFINED
    factory = assert_type(marker.default, Callable[[], Any])
    assert factory() == 1


@pytest.mark.parametrize("method", ["compile", "infer", "extend"])
def test_self_returning_methods_resolve_their_hints(method: str) -> None:
    """``get_type_hints`` resolves the ``Self`` return at runtime, not a ``NameError``."""
    assert get_type_hints(getattr(Schema, method))["return"] is Self


def test_string_transforms_take_and_return_a_string() -> None:
    """The string transforms are typed ``str`` in and out, like voluptuous."""
    assert assert_type(Lower("A"), str) == "a"
    assert assert_type(Upper("a"), str) == "A"
    assert assert_type(Capitalize("a"), str) == "A"
    assert assert_type(Title("a b"), str) == "A B"
    assert assert_type(Strip(" a "), str) == "a"
    assert Schema(All(str, Lower))("A") == "a"
    assert Schema(All(Strip, Lower))(" A ") == "a"
    assert Schema(All(HexColor(), Lower))("#ABC") == "#abc"


def test_bounds_accept_any_ordered_value() -> None:
    """Range, Clamp, and Length take ints, floats, and datetimes as bounds."""
    moment = datetime(2026, 1, 1, tzinfo=UTC)

    assert Range(min=0)(1) == 1
    assert Range(min=0.5, max=1)(0.75) == 0.75
    assert Range(min=moment)(moment) == moment
    assert Clamp(min=0, max=10)(11) == 10
    assert Length(min=1)("a") == "a"
    assert Length(max=2.5)("ab") == "ab"


def test_match_and_replace_take_a_string_or_a_compiled_pattern() -> None:
    """Match and Replace take a pattern string or a compiled pattern."""
    assert Match("a")("a") == "a"
    assert Match(re.compile("a"))("a") == "a"
    assert Match(re.compile(b"a"))(b"a") == b"a"
    assert Match(b"a")(b"a") == b"a"
    assert Replace("a", "b")("a") == "b"
    assert Replace(re.compile("a"), "b")("a") == "b"


def test_membership_takes_the_usual_containers() -> None:
    """In takes a dict, set, list, or keys view; NotIn takes any iterable."""
    options = {"a": 1, "b": 2}

    assert In(options)("a") == "a"
    assert In({"a", "b"})("a") == "a"
    assert In(["a", "b"])("a") == "a"
    assert In(options.keys())("a") == "a"
    assert In(range(3))(1) == 1
    assert NotIn(["a"])("b") == "b"
    assert NotIn(options.keys())("c") == "c"


def test_sequence_validators_take_their_schemas() -> None:
    """SomeOf takes a list; ExactSequence and Unordered take any iterable."""
    assert SomeOf([int, str], min_valid=1)(1) == 1
    assert ExactSequence([int, str])([1, "a"]) == [1, "a"]
    assert ExactSequence((int, str))((1, "a")) == (1, "a")
    assert Unordered((int, str))(["a", 1]) == ["a", 1]


@pytest.mark.parametrize(
    "function",
    [
        Capitalize,
        Lower,
        Strip,
        Title,
        Upper,
        Range.__init__,
        Clamp.__init__,
        Length.__init__,
        Match.__init__,
        Replace.__init__,
        In.__init__,
        NotIn.__init__,
        ExactSequence.__init__,
        Unordered.__init__,
        SomeOf.__init__,
    ],
)
def test_narrowed_signatures_resolve_their_hints(function: Callable[..., Any]) -> None:
    """``get_type_hints`` resolves every narrowed annotation at runtime."""
    assert get_type_hints(function)
