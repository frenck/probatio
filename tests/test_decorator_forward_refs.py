"""The ``probatio`` decorator with forward references Python 3.14 leaves unquoted.

From Python 3.14 an annotation is evaluated when it is first read (PEP 649), so a
function may name a class defined below it without quotes or ``from __future__
import annotations``. Reading such an annotation too early raises ``NameError``;
the decorator defers until the first call instead. This module deliberately has no
``from __future__ import annotations``, and every test needs 3.14.
"""

import asyncio
import sys
from dataclasses import dataclass

import pytest

from probatio import MultipleInvalid, SchemaError, probatio

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 14), reason="unquoted forward references need Python 3.14"
)


def test_unquoted_forward_reference_resolves_on_the_first_call() -> None:
    """A parameter typed with a class defined later validates once it exists."""

    @probatio
    def area(shape: Square, scale: int) -> int:  # noqa: F821
        return shape.side * shape.side * scale

    @dataclass
    class Square:
        side: int

    assert area({"side": 2}, 3) == 12
    with pytest.raises(MultipleInvalid) as caught:
        area({"side": "x"}, 1)
    assert caught.value.errors[0].path == ["shape", "side"]


def test_unquoted_forward_reference_on_a_coroutine_function() -> None:
    """A coroutine function with a later class defers and is still awaited."""

    @probatio
    async def side(shape: Square) -> int:  # noqa: F821
        return shape.side

    @dataclass
    class Square:
        side: int

    assert asyncio.run(side({"side": 5})) == 5


def test_unquoted_forward_reference_that_never_resolves() -> None:
    """A name that is never defined is a SchemaError naming the parameter."""

    @probatio
    def f(value: NeverDefined) -> int:  # type: ignore[name-defined]  # noqa: F821
        return value  # type: ignore[no-any-return]

    with pytest.raises(SchemaError, match="parameter 'value' of 'f'"):
        f(1)


def test_unresolved_return_does_not_block_the_parameters() -> None:
    """An unresolved return annotation, not validated, leaves the parameters working."""

    @probatio
    def f(value: int) -> NeverDefined:  # type: ignore[name-defined]  # noqa: F821
        return value

    assert f(3) == 3
    with pytest.raises(MultipleInvalid):
        f("x")


def test_unquoted_forward_reference_in_an_inherited_field_names_its_base() -> None:
    """An inherited field naming a missing class is reported with the base declaring it."""

    @dataclass
    class Base:
        x: NoSuchType  # noqa: F821

    @dataclass
    class Child(Base):
        y: int

    checked = probatio(Child)
    with pytest.raises(
        SchemaError, match=r"parameter 'x' of 'Child' \(declared on 'Base'\)"
    ):
        checked(x=1, y=2)
