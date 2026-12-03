"""Generic TypedDict inheritance with annotations evaluated, not left as strings.

From Python 3.14 a TypedDict may evaluate its inherited annotations again, so a
field copied from a base is an equal but new object. The other test modules use
``from __future__ import annotations``, which keeps every annotation a string and
hides that; this one deliberately does not.
"""

import typing

import pytest

from probatio import MultipleInvalid, TypedDictSchema

typing_extensions = pytest.importorskip("typing_extensions")


class StdBase[T](typing.TypedDict):
    """A generic TypedDict from ``typing``."""

    items: list[T]


class StdChild(StdBase[int]):
    """Inherits ``items`` with ``T`` bound to int."""


class ExtBase[T](typing_extensions.TypedDict):
    """A generic TypedDict from ``typing_extensions``."""

    items: list[T]


class ExtChild(ExtBase[int]):
    """Inherits ``items`` with ``T`` bound to int."""


class ExtNarrowed[U](ExtBase[object]):
    """Declares ``items`` again over its own parameter."""

    items: list[U]  # type: ignore[misc]


class QuotedBase[T](typing_extensions.TypedDict):
    """A generic TypedDict whose field is a forward reference."""

    items: "list[T]"


class ExtQuoted[T](QuotedBase[object]):
    """Declares ``items`` again with the same text, over its own ``T``."""

    items: "list[T]"  # type: ignore[misc]


@pytest.mark.parametrize("child", [StdChild, ExtChild], ids=["typing", "extensions"])
def test_inherited_field_keeps_the_base_binding(child: type) -> None:
    """An inherited ``list[T]`` field validates with the base's binding of ``T``."""
    schema = TypedDictSchema(child)
    assert schema({"items": [1]}) == {"items": [1]}
    with pytest.raises(MultipleInvalid):
        schema({"items": ["x"]})


@pytest.mark.parametrize("child", [ExtNarrowed, ExtQuoted], ids=["evaluated", "quoted"])
def test_redeclared_field_takes_the_subclass_binding(child: typing.Any) -> None:
    """A field declared again over the subclass's own parameter uses its binding."""
    schema = TypedDictSchema(child[int])
    assert schema({"items": [1]}) == {"items": [1]}
    with pytest.raises(MultipleInvalid):
        schema({"items": ["x"]})
