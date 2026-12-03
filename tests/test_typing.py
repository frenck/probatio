"""Static typing regressions: correct programs must type-check clean.

``just typecheck`` runs mypy and ty over this file next to the package, so an
``assert_type`` that stops holding fails the gate. At runtime ``assert_type`` only
returns its argument, so pytest runs the same code and checks the values agree.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Self, assert_type, get_type_hints

import pytest

import probatio
from probatio import UNDEFINED, Optional, Schema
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
