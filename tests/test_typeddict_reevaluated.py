"""Generic TypedDict inheritance with annotations evaluated, not left as strings.

The other test modules use ``from __future__ import annotations``, which keeps
every annotation a string; this one deliberately does not. A TypedDict erases its
bases from its MRO, so a subclass of a parameterized generic TypedDict is refused
in both spellings, while a bare generic base keeps its parameter free.
"""

import typing

import pytest

from probatio import MultipleInvalid, SchemaError, TypedDictSchema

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


class ExtBare(ExtBase):  # type: ignore[type-arg]
    """Inherits the generic base bare, so ``T`` stays free."""

    label: str


@pytest.mark.parametrize(
    "child",
    [StdChild, ExtChild, ExtNarrowed[int], ExtQuoted[int]],
    ids=["typing", "extensions", "evaluated", "quoted"],
)
def test_parameterized_generic_base_is_refused(child: typing.Any) -> None:
    """A subclass of a parameterized generic TypedDict is refused in both spellings."""
    with pytest.raises(SchemaError, match="parameterized generic TypedDict is not"):
        TypedDictSchema(child)


def test_bare_generic_base_keeps_its_parameter_free() -> None:
    """A bare generic base validates its fields with ``T`` unbound."""
    schema = TypedDictSchema(ExtBare)
    assert schema({"items": ["a", 1], "label": "x"}) == {
        "items": ["a", 1],
        "label": "x",
    }
    with pytest.raises(MultipleInvalid):
        schema({"items": "not a list", "label": "x"})
