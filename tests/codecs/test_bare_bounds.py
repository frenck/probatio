"""A Length, Range or MultipleOf with no typed sibling renders a typed document.

Each of them rejects a value it cannot measure. Their keywords alone constrain
one type only (``minLength`` strings, ``minimum`` numbers) and let every other
value through, so the document has to bring the type with it, in every position.
Each case below checks that the document accepts and rejects the same probe
values as the schema, and that strict mode has nothing to refuse.
"""

from __future__ import annotations

from typing import Any

import jsonschema
import pytest

from probatio import (
    All,
    Invalid,
    Length,
    Maybe,
    MultipleOf,
    Range,
    Schema,
    to_json_schema,
    to_openapi,
)
from probatio import Any as AnyOf
from probatio.codecs import UNSUPPORTED
from probatio.codecs.jsonschema import from_json_schema

_CASES = {
    "length": Length(min=1),
    "length_max": Length(max=2),
    "length_both": Length(min=1, max=2),
    "range_min": Range(min=1),
    "range_max": Range(max=5),
    "multiple_of": MultipleOf(2),
    "length_property": {"k": Length(min=1)},
    "range_property": {"k": Range(min=1)},
    "length_maybe": Maybe(Length(min=1)),
    "range_maybe": Maybe(Range(min=1)),
    "length_any_branch": AnyOf(Length(min=1), int),
    "range_any_branch": AnyOf(Range(min=1), str),
    "length_items": [Length(min=1)],
    "range_items": [Range(min=1)],
    "all_of_lengths": All(Length(min=1), Length(max=3)),
    "all_conflict_fallback": All(AnyOf([int], None), AnyOf([int], str), Length(min=1)),
    "all_decoded_pattern_range": All(from_json_schema({"pattern": "a"}), Range(min=1)),
    "all_decoded_length": All(from_json_schema({"minLength": 2}), Length(min=1)),
}

# ``True`` is left out: Python calls it the number 1 and JSON does not, a known
# difference every numeric keyword shares.
_PROBES: list[Any] = [
    None,
    0,
    1,
    3,
    10,
    2.5,
    "",
    "a",
    "abc",
    [],
    [1],
    [1, 2, 3],
    {},
    {"a": 1},
    {"k": ""},
    {"k": "a"},
    {"k": []},
    {"k": [1]},
    {"k": 5},
    {"k": "x"},
    [""],
    ["a"],
    [[]],
    [5],
]

_ENCODERS = {
    "json_schema": to_json_schema,
    "openapi_3.1": lambda schema, **kwargs: to_openapi(
        schema, openapi_version="3.1.0", **kwargs
    ),
}


def _accepts(schema: Schema, value: Any) -> bool:
    """Whether the schema accepts the value."""
    try:
        schema(value)
    except Invalid:
        return False

    return True


@pytest.mark.parametrize("encoder", list(_ENCODERS))
@pytest.mark.parametrize("case", list(_CASES))
def test_a_bound_with_no_typed_sibling_renders_exactly(case: str, encoder: str) -> None:
    """The document accepts exactly what the schema accepts, and strict agrees."""
    schema = Schema(_CASES[case])
    document = _ENCODERS[encoder](schema, strict=True)
    validator = jsonschema.Draft202012Validator(document)

    for value in _PROBES:
        assert validator.is_valid(value) == _accepts(schema, value), value


@pytest.mark.parametrize("encoder", list(_ENCODERS))
def test_a_range_beside_an_integer_stays_an_integer(encoder: str) -> None:
    """``All(int, Range(...))`` renders one integer schema, not number beside it."""
    document = _ENCODERS[encoder](Schema(All(int, Range(min=1))), strict=True)

    assert document == {"type": "integer", "minimum": 1}


@pytest.mark.parametrize("encoder", list(_ENCODERS))
def test_a_multiple_of_beside_an_integer_stays_an_integer(encoder: str) -> None:
    """``All(int, MultipleOf(...))`` renders one integer schema."""
    document = _ENCODERS[encoder](Schema(All(int, MultipleOf(2))), strict=True)

    assert document == {"type": "integer", "multipleOf": 2}


@pytest.mark.parametrize("encoder", list(_ENCODERS))
@pytest.mark.parametrize(
    "keywords",
    [{"minimum": 1}, {"multipleOf": 2}, {"minLength": 2}],
    ids=["minimum", "multiple_of", "min_length"],
)
def test_a_decoded_typeless_keyword_stays_untyped(
    keywords: dict[str, int], encoder: str
) -> None:
    """A decoded keyword lets other types pass, so it goes back out with no type."""
    document = _ENCODERS[encoder](from_json_schema(keywords), strict=True)

    assert document == keywords


@pytest.mark.parametrize("encoder", list(_ENCODERS))
def test_an_unbounded_range_or_length_renders_open(encoder: str) -> None:
    """``Range()`` and ``Length()`` check nothing, so they render as the empty schema."""
    for validator in (Range(), Length()):
        assert _ENCODERS[encoder](Schema(validator), strict=True) == {}


@pytest.mark.parametrize("encoder", list(_ENCODERS))
def test_a_custom_serializer_still_overrides_a_bound_inside_an_all(
    encoder: str,
) -> None:
    """The merge takes a bound bare, but a custom rendering of it wins first."""

    def custom(node: Any) -> Any:
        if isinstance(node, Range):
            return {"x-range": "custom"}
        return UNSUPPORTED

    document = _ENCODERS[encoder](
        Schema(All(int, Range(min=1))), custom_serializer=custom
    )

    assert document == {"type": "integer", "x-range": "custom"}


@pytest.mark.parametrize(
    ("custom", "bare"),
    [
        pytest.param({"minimum": 1}, "Range", id="number_bounds"),
        pytest.param({"minLength": 1}, "Length", id="length_bounds"),
    ],
)
@pytest.mark.parametrize("encoder", ["json_schema", "openapi"])
def test_a_custom_answer_inside_an_all_is_not_typed(
    custom: dict[str, Any], bare: str, encoder: str
) -> None:
    """Bounds a ``custom_serializer`` returns are the caller's, and stay untyped."""
    node = Range(min=1) if bare == "Range" else Length(min=1)

    def serializer(value: object) -> object:
        """Answer for the one bounds validator, defer on everything else."""
        return dict(custom) if value is node else UNSUPPORTED

    schema = Schema(All(node))
    if encoder == "json_schema":
        document = to_json_schema(schema, custom_serializer=serializer)
    else:
        document = to_openapi(schema, custom_serializer=serializer)

    assert document == custom


@pytest.mark.parametrize("bound", ["MultipleOf", "Range"])
@pytest.mark.parametrize("encoder", ["json_schema", "openapi"])
def test_a_number_bound_beside_a_union_still_rejects_other_types(
    bound: str, encoder: str
) -> None:
    """``type: number`` beside the ``anyOf`` intersects it, as the validator does."""
    from probatio import MultipleOf  # noqa: PLC0415

    node = MultipleOf(2) if bound == "MultipleOf" else Range(min=1)
    schema = Schema(All(AnyOf(int, str), node))
    encode = to_json_schema if encoder == "json_schema" else to_openapi
    validator = jsonschema.Draft202012Validator(encode(schema, strict=True))

    with pytest.raises(Invalid):
        schema("a")
    assert not validator.is_valid("a")
    assert validator.is_valid(4)


@pytest.mark.parametrize("encoder", ["json_schema", "openapi"])
def test_a_custom_length_beside_an_object_is_not_retargeted(encoder: str) -> None:
    """A ``minLength`` a ``custom_serializer`` returns is not moved onto ``minProperties``."""

    def predicate(value: object) -> object:
        """Accept anything; the custom answer below describes it."""
        return value

    def serializer(value: object) -> object:
        """Render the predicate as a string-length keyword."""
        return {"minLength": 2} if value is predicate else UNSUPPORTED

    schema = Schema(All(dict, predicate))
    encode = to_json_schema if encoder == "json_schema" else to_openapi
    document = encode(schema, custom_serializer=serializer)

    assert "minProperties" not in document
    assert jsonschema.Draft202012Validator(document).is_valid({})


@pytest.mark.parametrize("bound", ["MultipleOf", "Range"])
@pytest.mark.parametrize("encoder", ["json_schema", "openapi"])
def test_a_number_bound_beside_another_type_keeps_its_own_branch(
    bound: str, encoder: str
) -> None:
    """Beside ``str`` the bound is a typed branch, so no string passes, as in the schema."""
    from probatio import MultipleOf, SomeOf  # noqa: PLC0415

    node = MultipleOf(2) if bound == "MultipleOf" else Range(min=1)
    encode = to_json_schema if encoder == "json_schema" else to_openapi

    alone = Schema(All(str, node))
    with pytest.raises(Invalid):
        alone("a")
    assert not jsonschema.Draft202012Validator(encode(alone, strict=True)).is_valid("a")

    # Under exactly-one, a branch that let ``"a"`` through would reject it.
    one_of = Schema(SomeOf([All(str, node), str], min_valid=1, max_valid=1))
    assert one_of("a") == "a"
    assert jsonschema.Draft202012Validator(encode(one_of, strict=True)).is_valid("a")
