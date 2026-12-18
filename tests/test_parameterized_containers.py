"""A parameterized built-in container used as a schema validates its type arguments.

``list[int]`` is a generic alias, not a class, so compiled as a plain callable it
would run ``list(value)``: no item checked, and a string turned into a list of its
characters. voluptuous does that. Probatio reads the annotation the way
``DataclassSchema`` reads it on a field instead (issue #469).
"""

from __future__ import annotations

import typing
from collections.abc import Iterable

import pytest

from probatio import (
    ALLOW_EXTRA,
    All,
    CompilePolicy,
    EnsureList,
    Invalid,
    MultipleInvalid,
    Schema,
    SchemaError,
    set_compile_policy,
)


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
