"""A parameterized built-in container used as a schema validates its type arguments.

``list[int]`` is a generic alias, not a class, so compiled as a plain callable it
would run ``list(value)``: no item checked, and a string turned into a list of its
characters. voluptuous does that. Probatio reads the annotation the way
``DataclassSchema`` reads it on a field instead (issue #469).
"""

from __future__ import annotations

import dataclasses
import typing
from collections.abc import Iterable, Sequence

import pytest

from probatio import (
    ALLOW_EXTRA,
    REMOVE_EXTRA,
    All,
    Any,
    CompilePolicy,
    DataclassSchema,
    EnsureList,
    Invalid,
    Maybe,
    MultipleInvalid,
    Schema,
    SchemaError,
    set_compile_policy,
)


class _Row(typing.TypedDict):
    """A TypedDict row, to nest in a container."""

    id: int


@pytest.fixture(params=[CompilePolicy.OFF, CompilePolicy.ON], autouse=True)
def _policy(request: pytest.FixtureRequest) -> None:
    """Run each test interpreted and compiled."""
    set_compile_policy(request.param)


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        pytest.param(list[int], [1, 2], id="list"),
        pytest.param(typing.List[int], [1, 2], id="typing_list"),  # noqa: UP006
        pytest.param(set[str], {"a"}, id="set"),
        pytest.param(frozenset[str], frozenset({"a"}), id="frozenset"),
        pytest.param(dict[str, int], {"a": 1}, id="dict"),
        pytest.param(tuple[int, str], (1, "a"), id="tuple_pair"),
        pytest.param(tuple[int, ...], (1, 2, 3), id="tuple_variadic"),
        pytest.param(list[int | None], [1, None], id="list_of_optional"),
        pytest.param(list[dict[str, int]], [{"a": 1}], id="nested"),
        pytest.param(list[...], ["anything", 1], id="list_of_ellipsis"),
        pytest.param(list[list[...]], [[1], []], id="nested_ellipsis"),
        pytest.param(tuple[()], (), id="empty_tuple"),
        pytest.param(typing.Tuple[()], (), id="typing_empty_tuple"),  # noqa: UP006
        pytest.param(list[_Row], [{"id": 1}], id="typed_dict_items"),
    ],
)
def test_a_matching_value_passes(schema: object, value: object) -> None:
    """A value of the declared container and item types comes back unchanged."""
    assert Schema(schema)(value) == value


@pytest.mark.parametrize(
    ("schema", "value", "message"),
    [
        pytest.param(list[int], ["x"], "expected int at '[0]'", id="list_item"),
        pytest.param(
            typing.List[int],  # noqa: UP006
            ["x"],
            "expected int at '[0]'",
            id="typing_list_item",
        ),
        pytest.param(list[int], "abc", "expected a list", id="string_for_list"),
        pytest.param(list[int], (1, 2), "expected a list", id="tuple_for_list"),
        pytest.param(dict[str, str], {"a": 1}, "expected str at 'a'", id="dict_value"),
        pytest.param(
            dict[str, str], [("a", "b")], "expected a mapping", id="pairs_for_dict"
        ),
        pytest.param(set[int], "ab", "expected a set", id="string_for_set"),
        pytest.param(tuple[int, str], (1, 2), "expected str at '[1]'", id="tuple_pair"),
        pytest.param(
            {str: dict[str, int]},
            {"k": {"a": "b"}},
            "expected int at 'k.a'",
            id="nested_in_a_mapping",
        ),
        pytest.param(list[...], "abc", "expected list", id="list_of_ellipsis"),
        pytest.param(
            tuple[()], (1,), "expected a sequence of 0 items", id="empty_tuple"
        ),
        pytest.param(
            typing.Tuple[()],  # noqa: UP006
            [1],
            "expected a sequence of 0 items",
            id="typing_empty_tuple",
        ),
    ],
)
def test_a_wrong_value_is_rejected_not_converted(
    schema: object, value: object, message: str
) -> None:
    """A wrong item or container type raises, where ``list(value)`` would convert."""
    with pytest.raises(Invalid) as caught:
        Schema(schema)(value)

    assert str(caught.value) == message


def test_a_parameterized_container_matches_the_dataclass_reading() -> None:
    """``Schema(list[int])`` and ``Schema([int])`` give the same result and errors."""
    plain = Schema({"ids": [int]})
    generic = Schema({"ids": list[int]})

    assert generic({"ids": [1]}) == plain({"ids": [1]})
    with pytest.raises(MultipleInvalid) as from_generic:
        generic({"ids": [1, "x", 2.5]})
    with pytest.raises(MultipleInvalid) as from_plain:
        plain({"ids": [1, "x", 2.5]})

    assert [e.path for e in from_generic.value.errors] == [
        e.path for e in from_plain.value.errors
    ]


def test_an_extra_policy_reaches_a_mapping_inside_a_container() -> None:
    """``ALLOW_EXTRA`` on the schema applies to a ``dict[...]`` nested in it."""
    schema = Schema({"a": list[dict[str, int]]}, extra=ALLOW_EXTRA)

    assert schema({"a": [{"x": 1}], "b": 2}) == {"a": [{"x": 1}], "b": 2}


def test_ensure_list_keeps_a_single_value_working() -> None:
    """A schema that took a lone value through ``list(...)`` can say so instead."""
    schema = Schema(All(EnsureList(), list[str]))

    assert schema("device") == ["device"]
    assert schema(["a", "b"]) == ["a", "b"]


def test_a_type_argument_that_cannot_be_validated_is_refused() -> None:
    """``list[Iterable[int]]`` raises ``SchemaError`` rather than check nothing."""
    # Built on the first call under lazy building, so the call is part of it.
    with pytest.raises(SchemaError, match="Iterable"):
        Schema(list[Iterable[int]])([1])


@pytest.mark.parametrize(
    "wrap",
    [All, Any, Maybe],
    ids=["all", "any", "maybe"],
)
def test_an_extra_policy_reaches_a_mapping_through_a_combinator(
    wrap: typing.Callable[[object], object],
) -> None:
    """A combinator rebinds to the schema's policy for a ``dict[...]`` it holds."""
    schema = Schema(wrap(dict[str, int]), extra=REMOVE_EXTRA)

    assert schema({1: 2, "a": 3}) == {"a": 3}


def test_an_extra_policy_reaches_a_typed_dict_inside_a_container() -> None:
    """``REMOVE_EXTRA`` on the schema drops an unknown key of a nested TypedDict."""
    schema = Schema(list[_Row], extra=REMOVE_EXTRA)

    assert schema([{"id": 1, "junk": 2}]) == [{"id": 1}]


def test_a_typed_dict_inside_a_container_is_strict_by_default() -> None:
    """Without a policy, an unknown key of a nested TypedDict is still refused."""
    with pytest.raises(Invalid, match="junk"):
        Schema(list[_Row])([{"id": 1, "junk": 2}])


def test_an_empty_tuple_field_takes_only_the_empty_tuple() -> None:
    """A ``tuple[()]`` dataclass field is the empty tuple, not any tuple."""

    @dataclasses.dataclass
    class Empty:
        nothing: tuple[()]

    schema = DataclassSchema(Empty)

    assert schema({"nothing": ()}) == Empty(nothing=())
    with pytest.raises(Invalid):
        schema({"nothing": (1,)})


def test_a_fixed_tuple_hands_the_policy_to_its_positions() -> None:
    """``REMOVE_EXTRA`` reaches a mapping in a ``tuple[...]`` position too."""
    schema = Schema(tuple[dict[int, str]], extra=REMOVE_EXTRA)

    assert schema(({1: "a", "x": 1},)) == ({1: "a"},)
    with pytest.raises(Invalid, match="x"):
        Schema(tuple[dict[int, str]])(({1: "a", "x": 1},))


def test_a_fixed_tuple_field_hands_the_policy_to_its_positions() -> None:
    """A dataclass field ``tuple[dict[...]]`` drops unknown keys under ``REMOVE_EXTRA``."""

    @dataclasses.dataclass
    class Pair:
        first: tuple[dict[int, str]]

    schema = DataclassSchema(Pair, extra=REMOVE_EXTRA)

    assert schema({"first": ({1: "a", "x": 1},)}) == Pair(first=({1: "a"},))


class _Unhashable(type):
    """A metaclass whose classes cannot be hashed."""

    __hash__ = None  # type: ignore[assignment]


class _Box[T](metaclass=_Unhashable):
    """A generic class with an unhashable metaclass."""


def test_a_generic_alias_with_an_unhashable_origin_still_builds() -> None:
    """Only a built-in container is translated; this one is never hashed to ask."""
    Schema(_Box[int])


@pytest.mark.parametrize(
    "annotation",
    [dict[str], list[int, str], set[int, str], frozenset[int, str]],  # type: ignore[misc]
    ids=["dict_one", "list_two", "set_two", "frozenset_two"],
)
def test_a_wrong_number_of_type_arguments_is_refused(annotation: object) -> None:
    """``dict[str]`` raises ``SchemaError`` instead of failing or ignoring a spare."""
    with pytest.raises(SchemaError, match="type argument"):
        Schema(annotation)([])

    holder = dataclasses.make_dataclass("Holder", [("field", annotation)])
    with pytest.raises(SchemaError, match="type argument"):
        DataclassSchema(holder)


def test_an_abstract_sequence_of_ellipsis_is_refused() -> None:
    """``Sequence[...]`` names no item type and would take a string, so it is refused."""

    @dataclasses.dataclass
    class Holder:
        items: Sequence[...]  # type: ignore[misc]

    with pytest.raises(SchemaError, match="Ellipsis"):
        DataclassSchema(Holder)


class _RaisingEquality(type):
    """A metaclass whose classes raise when compared with ``==``."""

    def __eq__(cls, other: object) -> bool:
        """Refuse to be compared."""
        message = "compared"
        raise RuntimeError(message)

    __hash__ = type.__hash__


class _Item(metaclass=_RaisingEquality):
    """An item class nobody may compare."""


def test_a_type_argument_is_never_compared_with_equality() -> None:
    """Building ``tuple[_Item]`` asks for ``Ellipsis`` by identity, not by ``==``."""
    item = _Item()

    assert Schema(tuple[_Item])((item,)) == (item,)

    @dataclasses.dataclass
    class Holder:
        single: tuple[_Item]

    assert DataclassSchema(Holder)({"single": (item,)}) == Holder(single=(item,))
