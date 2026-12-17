"""Tests for ``_error_factory``, which builds the error a ``clsoverride`` names."""

from __future__ import annotations

from typing import Any, Self

import pytest

from probatio import IsTrue, MultipleInvalid, Schema
from probatio.error import EmailInvalid, Invalid, TrueInvalid
from probatio.validators._base import _error_factory


class _Plain(Invalid):
    """Leaves construction to Probatio's classes."""


class _OwnInit(Invalid):
    """Takes the message alone, the way voluptuous constructs an override."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class _OwnNew(Invalid):
    """Has a ``__new__`` of its own and Probatio's ``__init__``."""

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:  # noqa: ARG004
        return super().__new__(cls)


class _Grandchild(_OwnInit):
    """Inherits a caller's constructor from its parent."""


class _BuiltinSubclass(EmailInvalid):
    """Subclasses a Probatio error class without touching construction."""


class _Meta(type):
    """A metaclass that leaves the call alone."""


class _WithMeta(Invalid, metaclass=_Meta):
    """Built by a custom metaclass that does not change construction."""


class _CallingMeta(type):
    """A metaclass with its own ``__call__``, which takes the message alone."""

    def __call__(cls, message: str) -> Any:
        return super().__call__(message)


class _WithCallingMeta(Invalid, metaclass=_CallingMeta):
    """Built through a metaclass ``__call__`` the caller wrote."""


def test_no_override_returns_the_default_class() -> None:
    """Without an override the default class itself builds the error."""
    assert _error_factory(None, TrueInvalid) is TrueInvalid


@pytest.mark.parametrize("override", [_Plain, _BuiltinSubclass, _WithMeta])
def test_an_override_probatio_constructs_is_used_as_is(override: type[Invalid]) -> None:
    """An override Probatio constructs keeps the translation key and lazy message."""
    make_error = _error_factory(override, TrueInvalid)
    error = make_error(None, translation_key="value_was_not_true")

    assert make_error is override
    assert error.translation_key == "value_was_not_true"
    assert error.msg == "value was not true"


@pytest.mark.parametrize("override", [_OwnInit, _OwnNew, _Grandchild, _WithCallingMeta])
def test_an_override_with_its_own_constructor_gets_the_message_alone(
    override: type[Invalid],
) -> None:
    """An override that builds itself is called with only the message text."""
    make_error = _error_factory(override, TrueInvalid)

    default = make_error(None, translation_key="value_was_not_true")
    custom = make_error("custom", translation_key="value_was_not_true")

    assert type(default) is override
    assert default.args == ("value was not true",)
    assert default.msg == default.error_message == "value was not true"
    assert custom.args == ("custom",)
    assert custom.msg == "custom"
    # The key still rides along, for a consumer that renders its own language.
    assert default.translation_key == custom.translation_key == "value_was_not_true"


def test_a_message_only_override_without_a_key_keeps_none() -> None:
    """With no message and no key there is nothing to render, so None is passed."""
    error = _error_factory(_OwnInit, TrueInvalid)(None, translation_key=None)

    assert error.args == (None,)


def test_an_override_that_needs_more_than_the_message_fails_when_it_is_raised() -> None:
    """A constructor with a second required argument raises its own TypeError, as in voluptuous."""

    class TwoArguments(Invalid):
        def __init__(self, message: str, extra: str) -> None:
            super().__init__(f"{message} ({extra})")

    make_error = _error_factory(TwoArguments, TrueInvalid)

    with pytest.raises(TypeError, match="extra"):
        make_error(None, translation_key="value_was_not_true")


def test_a_constructor_error_of_its_own_propagates() -> None:
    """A TypeError the override's own constructor raises is not hidden."""

    class Raising(Invalid):
        def __init__(self, message: str) -> None:
            problem = f"refused {message}"
            raise TypeError(problem)

    make_error = _error_factory(Raising, TrueInvalid)

    with pytest.raises(TypeError, match="refused custom"):
        make_error("custom", translation_key="value_was_not_true")


@pytest.mark.parametrize("compile_schema", [False, True])
def test_a_message_only_override_through_a_schema(*, compile_schema: bool) -> None:
    """The override is raised with its path in either engine, compiled included."""
    schema = Schema({"k": IsTrue(clsoverride=_OwnInit)}, compile=compile_schema)

    with pytest.raises(MultipleInvalid) as caught:
        schema({"k": 0})

    assert (getattr(schema._compiled, "__name__", "") == "_validate") is compile_schema

    error = caught.value.errors[0]
    assert type(error) is _OwnInit
    assert error.path == ["k"]
    assert error.msg == "value was not true"
    assert str(error) == "value was not true at 'k'"
