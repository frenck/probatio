"""Tests for ``Invalid.as_dict``: the structured layer, safe to JSON-encode."""

from __future__ import annotations

import json
import math
from datetime import date
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from probatio import (
    All,
    Boolean,
    Coerce,
    Contains,
    Date,
    Email,
    ExactSequence,
    Exclusive,
    In,
    Inclusive,
    Length,
    Match,
    MultipleInvalid,
    NotIn,
    Range,
    Required,
    Schema,
    Secret,
    Unordered,
    Url,
)
from probatio import (
    Any as AnyOf,
)
from probatio.error import (
    Invalid,
    RangeInvalid,
    TypeInvalid,
    _json_value,
)
from probatio.markers import VirtualPathComponent


class Color(Enum):
    """A plain enum, whose members JSON cannot encode."""

    RED = "red"
    BLUE = "blue"


class Level(IntEnum):
    """An integer enum."""

    LOW = 1


class Mode(StrEnum):
    """A string enum."""

    AUTO = "auto"


class Port(int):
    """An int subclass that is not an enum."""


class Opaque:
    """An object JSON knows nothing about, with a readable ``str``."""

    def __str__(self) -> str:
        """Render a fixed name."""
        return "opaque"


def _errors(schema: Schema, data: Any) -> list[Invalid]:
    """Validate data that must fail, and return the collected errors."""
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    return caught.value.errors


def _roundtrip(rendered: dict[str, Any]) -> Any:
    """Encode strictly (no NaN or Infinity) and decode again."""
    return json.loads(json.dumps(rendered, allow_nan=False))


def test_enum_key_path_is_its_value() -> None:
    """An enum key in the path renders as the member's value."""
    (error,) = _errors(Schema({Color.RED: int}), {Color.RED: "x"})
    assert error.path == [Color.RED]
    assert _roundtrip(error.as_dict())["path"] == ["red"]


def test_enum_placeholder_is_its_value() -> None:
    """An enum placeholder renders as the member's value."""
    error = Invalid("bad", placeholders={"color": Color.BLUE, "level": Level.LOW})
    assert _roundtrip(error.as_dict())["placeholders"] == {"color": "blue", "level": 1}
    assert error.placeholders["color"] is Color.BLUE


def test_date_placeholder_is_text() -> None:
    """A date bound reaches the placeholders as text."""
    (error,) = _errors(
        Schema({"d": Range(min=date(2020, 1, 1))}), {"d": date(2019, 1, 1)}
    )
    rendered = _roundtrip(error.as_dict())
    assert rendered["placeholders"]["min"] == "2020-01-01"
    assert error.placeholders["min"] == date(2020, 1, 1)


def test_tuple_key_path_is_text() -> None:
    """A tuple key renders as one text segment, not a nested JSON list."""
    (error,) = _errors(Schema({tuple: int}), {(1, 2): "x"})
    assert _roundtrip(error.as_dict())["path"] == ["(1, 2)"]


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        (2**64 - 1, 2**64 - 1),
        (-(2**63), -(2**63)),
        (2**64, str(2**64)),
        (2**70, str(2**70)),
        (-(2**63) - 1, str(-(2**63) - 1)),
        (True, True),
        (False, False),
        (1.5, "1.5"),
        (None, "None"),
        (Opaque(), "opaque"),
        (Level.LOW, 1),
        (Mode.AUTO, "auto"),
    ],
)
def test_path_segment_conversion(segment: Any, expected: Any) -> None:
    """A path segment becomes a str, a 64-bit int, or a bool."""
    rendered = TypeInvalid("bad", path=["a", segment, 0]).as_dict()
    assert rendered["path"] == ["a", expected, 0]
    assert type(rendered["path"][1]) is type(expected)


def test_large_integer_key_is_text() -> None:
    """A key past 64 bits renders as text through a real schema."""
    (error,) = _errors(Schema({int: str}), {2**70: 1})
    assert _roundtrip(error.as_dict())["path"] == [str(2**70)]


def test_str_subclass_segment_is_plain_str() -> None:
    """A str subclass in the path (not trailing a group) becomes a plain str."""
    rendered = Invalid("bad", path=[VirtualPathComponent("g"), "x"]).as_dict()
    assert rendered["path"] == ["g", "x"]
    assert type(rendered["path"][0]) is str


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (math.nan, "nan"),
        (math.inf, "inf"),
        (-math.inf, "-inf"),
        (1.5, 1.5),
        (2**70, str(2**70)),
        (True, True),
        (None, None),
        (Mode.AUTO, "auto"),
        (VirtualPathComponent("g"), "g"),
        (Port(8080), 8080),
        (Port(2**70), str(2**70)),
        (Decimal("1.10"), "1.10"),
        ((1, (2, 3)), [1, [2, 3]]),
        ({"b", "a", "c"}, ["a", "b", "c"]),
        (frozenset({3, 1, 2}), [1, 2, 3]),
    ],
)
def test_placeholder_value_conversion(value: Any, expected: Any) -> None:
    """A placeholder value is converted to something strict JSON carries."""
    rendered = Invalid("bad", placeholders={"value": value}).as_dict()
    assert _roundtrip(rendered)["placeholders"]["value"] == expected


def test_set_order_is_stable() -> None:
    """A set renders in repr order, whatever order it iterates in."""
    first = Invalid("bad", context={"s": {"zeta", "alpha", "mu"}}).as_dict()
    second = Invalid("bad", context={"s": {"mu", "zeta", "alpha"}}).as_dict()
    assert first["context"]["s"] == ["alpha", "mu", "zeta"]
    assert first == second


def test_nested_mapping_keys_become_str() -> None:
    """Keys of a nested mapping become str, an enum key as its value."""
    context = {"by_color": {Color.RED: 1, 2: {Level.LOW: date(2020, 1, 1)}}}
    rendered = _roundtrip(Invalid("bad", context=context).as_dict())
    assert rendered["context"] == {"by_color": {"red": 1, "2": {"1": "2020-01-01"}}}
    assert Color.RED in context["by_color"]


def test_self_referencing_container_renders_a_marker() -> None:
    """A container inside itself renders as a marker instead of recursing."""
    loop: list[Any] = [1]
    loop.append(loop)
    mapping: dict[str, Any] = {"a": 1}
    mapping["self"] = mapping
    rendered = Invalid("bad", context={"loop": loop, "map": mapping}).as_dict()
    assert _roundtrip(rendered)["context"] == {
        "loop": [1, "..."],
        "map": {"a": 1, "self": "..."},
    }


def test_root_mapping_holding_itself_renders_a_marker() -> None:
    """A context that holds itself renders the marker at its first level."""
    context: dict[str, Any] = {"a": 1}
    context["self"] = context
    rendered = Invalid("bad", context=context).as_dict()
    assert _roundtrip(rendered)["context"] == {"a": 1, "self": "..."}


def test_integer_past_the_digit_limit_renders_as_hex() -> None:
    """An integer too long for str() renders as hex instead of raising."""
    huge = 2**15000
    # Keys of any type, as a caller's own error may carry them.
    placeholders: dict[Any, Any] = {huge: 1}
    rendered = Invalid(
        "bad", path=[huge], context={"value": huge}, placeholders=placeholders
    ).as_dict()
    decoded = _roundtrip(rendered)
    assert decoded["path"] == [hex(huge)]
    assert decoded["context"] == {"value": hex(huge)}
    assert decoded["placeholders"] == {hex(huge): 1}


def test_container_past_the_digit_limit_renders_its_type_name() -> None:
    """A tuple holding a too-long integer renders as its type name, not raising."""
    huge = (10**5000,)
    context: dict[Any, Any] = {huge: huge}
    decoded = _roundtrip(Invalid("bad", path=[huge], context=context).as_dict())
    assert decoded["path"] == ["<tuple>"]
    # As a value the tuple is a list, and its integer goes the hex way.
    assert decoded["context"] == {"<tuple>": [hex(10**5000)]}


class _Unprintable:
    """An object whose str() and repr() both raise."""

    def __str__(self) -> str:
        """Refuse to render."""
        raise RuntimeError

    def __repr__(self) -> str:
        """Refuse to render."""
        raise RuntimeError


def test_unrenderable_values_render_their_type_name() -> None:
    """A value whose str() or repr() raises renders as its type name instead."""
    context = {"object": _Unprintable(), "set": {10**5000, 1}}
    decoded = _roundtrip(Invalid("bad", context=context).as_dict())
    assert decoded["context"]["object"] == "<_Unprintable>"
    assert sorted(decoded["context"]["set"], key=str) == sorted(
        [1, hex(10**5000)], key=str
    )


class _SwappingFloat(float):
    """A float subclass whose conversion to float says something else."""

    def __float__(self) -> float:
        """Claim to be NaN."""
        return math.nan


def test_float_subclass_renders_its_own_value() -> None:
    """A float subclass renders its own value, not what its __float__ claims."""
    decoded = _roundtrip(Invalid("bad", context={"f": _SwappingFloat(1.5)}).as_dict())
    assert decoded["context"] == {"f": 1.5}


class _SwappingInt(int):
    """An int subclass whose conversion and rendering say something else."""

    def __int__(self) -> int:
        """Claim to be huge."""
        return 2**100

    def __repr__(self) -> str:
        """Claim another value."""
        return "nope"

    __str__ = __repr__


def test_int_subclass_renders_its_own_value() -> None:
    """An int subclass renders its own value, as a value, key, and path segment."""
    value = _SwappingInt(7)
    context: dict[Any, Any] = {"n": value, value: 1}
    decoded = _roundtrip(Invalid("bad", path=[value], context=context).as_dict())
    assert decoded["path"] == [7]
    assert decoded["context"] == {"n": 7, "7": 1}


def test_required_exclusive_group_keeps_its_name() -> None:
    """An empty required Exclusive group names the group in its placeholders."""
    schema = Schema({Exclusive("a", "g", required=True): int, Exclusive("b", "g"): int})
    (error,) = _errors(schema, {})
    rendered = _roundtrip(error.as_dict())
    assert rendered["path"] == []
    assert rendered["placeholders"]["group"] == "g"


class _Inner(Enum):
    """An enum whose member is the value of another enum's member."""

    KEY = "key"


class _Outer(Enum):
    """An enum whose member's value is itself an enum member."""

    KEY = _Inner.KEY


def test_nested_enum_mapping_key_unwraps_fully() -> None:
    """An enum key unwraps to its plain value; another key becomes its str()."""
    context: dict[Any, Any] = {_Outer.KEY: 1, (1, 2): 2}
    rendered = Invalid("bad", context=context, path=[_Outer.KEY]).as_dict()
    decoded = _roundtrip(rendered)
    assert decoded["context"] == {"key": 1, "(1, 2)": 2}
    assert decoded["path"] == ["key"]


class _LegacyInvalid(Invalid):
    """An error subclass whose as_dict predates the path keyword."""

    def as_dict(self) -> dict[str, Any]:  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        """Render the error the old way."""
        return {"message": self.msg}


def test_multiple_invalid_without_path_keeps_legacy_subclasses_working() -> None:
    """A collection rendered without a path calls each error's as_dict bare."""
    collection = MultipleInvalid([_LegacyInvalid("old")])
    assert collection.as_dict() == {"errors": [{"message": "old"}]}


def test_shared_container_is_not_a_cycle() -> None:
    """The same container twice side by side renders twice, not as a marker."""
    shared = [1, 2]
    rendered = Invalid("bad", context={"pair": [shared, shared]}).as_dict()
    assert rendered["context"]["pair"] == [[1, 2], [1, 2]]


def _nested_list(depth: int) -> list[Any]:
    """Return an empty list wrapped in ``depth`` more single-item lists."""
    value: list[Any] = []
    for _ in range(depth):
        value = [value]
    return value


def test_deeply_nested_offending_value_renders_without_recursion_error() -> None:
    """A placeholder nested past the depth cap ends in a type name, not a RecursionError."""
    (error,) = _errors(
        Schema({"a": Unordered([int, int])}), {"a": [_nested_list(1500), 1]}
    )
    rendered = _roundtrip(error.as_dict())

    depth = 0
    item = rendered["placeholders"]["item"]
    while isinstance(item, list):
        (item,) = item
        depth += 1
    assert item == "<list>"
    assert depth < 100


def test_a_long_chain_of_enum_members_renders_without_recursion_error() -> None:
    """An enum member whose value is a member, a thousand times over, still renders."""
    value: Any = "leaf"
    for index in range(1100):
        value = Enum(f"Link{index}", {"MEMBER": value}).MEMBER  # type: ignore[misc]

    rendered = Invalid("bad", context={"value": value}).as_dict()
    assert rendered["context"]["value"] == "leaf"


def test_an_enum_member_that_is_its_own_value_renders_as_a_cycle() -> None:
    """A member whose value leads back to itself ends in the cycle marker, not a hang."""

    class _Loop(Enum):
        MEMBER = "placeholder"

    _Loop.MEMBER._value_ = _Loop.MEMBER

    rendered = Invalid("bad", context={"value": _Loop.MEMBER}).as_dict()
    assert rendered["context"]["value"] == "..."


def test_moderately_nested_value_renders_in_full() -> None:
    """A placeholder nested a few levels deep renders all the way down, as before."""
    rendered = Invalid("bad", context={"value": _nested_list(5)}).as_dict()
    assert rendered["context"]["value"] == [[[[[[]]]]]]


_EXCLUSIVE = {Exclusive("a", "g"): int, Exclusive("b", "g"): int}


@pytest.mark.parametrize(
    ("schema", "data", "path", "rendered_at"),
    [
        (Schema(_EXCLUSIVE), {"a": 1, "b": 2}, [], "at '<g>'"),
        (Schema({"n": _EXCLUSIVE}), {"n": {"a": 1, "b": 2}}, ["n"], "at 'n.<g>'"),
    ],
)
def test_exclusive_group_segment_is_dropped(
    schema: Schema, data: Any, path: list[str], rendered_at: str
) -> None:
    """An Exclusive failure points at the mapping, not at a fake key."""
    (error,) = _errors(schema, data)
    rendered = _roundtrip(error.as_dict())
    assert rendered["path"] == path
    assert rendered["placeholders"]["group"] == "g"
    assert isinstance(error.path[-1], VirtualPathComponent)
    assert str(error).endswith(rendered_at)


def test_inclusive_group_segment_is_dropped() -> None:
    """An Inclusive failure in a nested mapping points at that mapping."""
    schema = Schema({"n": {Inclusive("a", "g"): int, Inclusive("b", "g"): int}})
    (error,) = _errors(schema, {"n": {"a": 1}})
    assert _roundtrip(error.as_dict())["path"] == ["n"]
    assert error.path == ["n", "g"]
    assert str(error).endswith("at 'n.<g>'")


def test_only_a_trailing_group_segment_is_dropped() -> None:
    """A group segment in the middle of a path stays, as plain text."""
    group = VirtualPathComponent("g")
    assert Invalid("bad", path=[group, 1]).as_dict()["path"] == ["g", 1]
    assert Invalid("bad", path=["n", group]).as_dict()["path"] == ["n"]


def test_path_argument_relocates_without_mutating() -> None:
    """path= renders the error elsewhere, converted, and leaves it as it was."""
    error = TypeInvalid("bad", path=["a", 1])
    rendered = error.as_dict(path=["outer", Color.RED, (1, 2), 2**70])
    assert rendered["path"] == ["outer", "red", "(1, 2)", str(2**70)]
    assert error.path == ["a", 1]
    assert error.as_dict(path=("x", VirtualPathComponent("g")))["path"] == ["x"]


def test_path_argument_empty_is_the_root() -> None:
    """path=[] renders at the root, while None keeps the error's own path."""
    error = TypeInvalid("bad", path=["a"])
    assert error.as_dict(path=[])["path"] == []
    assert error.as_dict(path=None)["path"] == ["a"]


def test_raw_values_are_left_alone() -> None:
    """as_dict converts a copy; path, context, and placeholders keep the objects."""
    bound = date(2020, 1, 1)
    error = RangeInvalid(
        "bad", path=[Color.RED], context={"min": bound}, placeholders={"min": bound}
    )
    error.as_dict()
    assert error.path == [Color.RED]
    assert error.context == {"min": bound}
    assert error.placeholders == {"min": bound}


def test_multiple_invalid_flattens_nested_collections() -> None:
    """Nested collections flatten depth first, in order; empty ones add nothing."""
    collection = MultipleInvalid(
        [
            TypeInvalid("first", path=["a"]),
            MultipleInvalid(
                [
                    TypeInvalid("second", path=["b"]),
                    MultipleInvalid([TypeInvalid("third", path=[Color.RED])]),
                ]
            ),
            MultipleInvalid([]),
            TypeInvalid("fourth", path=["d"]),
        ]
    )
    rendered = _roundtrip(collection.as_dict())
    assert [entry["message"] for entry in rendered["errors"]] == [
        "first",
        "second",
        "third",
        "fourth",
    ]
    assert rendered["errors"][2]["path"] == ["red"]
    assert MultipleInvalid([]).as_dict() == {"errors": []}


def test_multiple_invalid_path_applies_to_every_error() -> None:
    """A path given to a collection renders every error in it at that path."""
    collection = MultipleInvalid(
        [
            TypeInvalid("first", path=["a"]),
            MultipleInvalid([TypeInvalid("second", path=["b", 1])]),
        ]
    )
    rendered = _roundtrip(collection.as_dict(path=["request", Color.RED]))
    assert [entry["path"] for entry in rendered["errors"]] == [
        ["request", "red"],
        ["request", "red"],
    ]
    assert collection.errors[0].path == ["a"]


def test_suggestion_candidates_reach_the_context() -> None:
    """The close matches of an In near miss appear in the context."""
    (error,) = _errors(Schema({"m": In([Mode.AUTO, "manual"])}), {"m": "atuo"})
    assert _roundtrip(error.as_dict())["context"]["candidates"] == ["auto"]


def test_secret_error_dict_is_scrubbed() -> None:
    """A secret error renders the generic message with nothing that quotes it."""
    schema = Schema({Required(Secret("password")): In(["hunter2"])})
    (error,) = _errors(schema, {"password": "hunter3"})
    assert _roundtrip(error.as_dict()) == {
        "code": "not_in_list",
        "message": "not a valid value",
        "path": ["password"],
        "secret": True,
        "context": {},
        "translation_key": "not_a_valid_value",
        "placeholders": {},
    }


# A failing input for a broad set of the built-in validators, wrapped in a
# mapping under awkward keys, so every error and its path pass through as_dict.
_FAILURES: list[tuple[Any, Any]] = [
    (int, "x"),
    (Coerce(int), "x"),
    (Range(min=date(2020, 1, 1)), date(2019, 1, 1)),
    (Range(min=1.5, max=2.5), 3.0),
    (Length(min=2), [1]),
    (Match(r"^a"), "b"),
    (In({Color.RED, Color.BLUE}), "green"),
    (In(["auto", "manual"]), "atuo"),
    (NotIn([Color.RED]), Color.RED),
    (Contains(Color.RED), [Color.BLUE]),
    (ExactSequence([int, str]), ["x", 1]),
    (AnyOf(int, Color), "x"),
    (All(str, Length(max=1)), "long"),
    (Boolean(), "maybe"),
    (Date(), "not a date"),
    (Email(), "not an email"),
    (Url(), "not a url"),
    (Color, "green"),
    ({"inner": int}, {"inner": "x"}),
    ({"inner": int}, {"extra": 1}),
    ([int], [1, "x"]),
    (frozenset, [1]),
]


@pytest.mark.parametrize(("validator", "value"), _FAILURES)
@pytest.mark.parametrize("key", ["plain", Color.RED, (1, 2), 2**70, None])
def test_built_in_failures_encode(validator: Any, value: Any, key: Any) -> None:
    """Every error a built-in validator raises encodes as strict JSON."""
    schema = Schema({key: validator})
    with pytest.raises(MultipleInvalid) as caught:
        schema({key: value})
    _roundtrip(caught.value.as_dict())
    for error in caught.value.errors:
        _roundtrip(error.as_dict())


# Values JSON knows nothing about, nested in every container shape.
_awkward = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text()
    | st.dates()
    | st.decimals()
    | st.sampled_from([Color.RED, Level.LOW, Mode.AUTO, Opaque()])
    | st.binary(),
    lambda children: (
        st.lists(children)
        | st.tuples(children, children)
        | st.frozensets(st.integers() | st.text())
        | st.dictionaries(
            st.text() | st.integers() | st.sampled_from([Color.RED, Level.LOW]),
            children,
        )
    ),
    max_leaves=20,
)


@given(_awkward)
def test_any_value_encodes(value: Any) -> None:
    """Whatever a caller puts in context or placeholders encodes as strict JSON."""
    error = Invalid(
        "bad", path=[value], context={"v": value}, placeholders={"v": value}
    )
    _roundtrip(error.as_dict())
    json.dumps(_json_value(value, frozenset()), allow_nan=False)
