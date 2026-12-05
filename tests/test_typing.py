"""Static typing regressions: correct programs must type-check clean.

``just typecheck`` runs mypy and ty over this file next to the package, so an
``assert_type`` that stops holding fails the gate. At runtime ``assert_type`` only
returns its argument, so pytest runs the same code and checks the values agree.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Self, TypedDict, assert_type, get_type_hints

import pytest

import probatio
from probatio import (
    UNDEFINED,
    All,
    Capitalize,
    Clamp,
    Coerce,
    DataclassSchema,
    EnsureList,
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
    TypedDictSchema,
    Unordered,
    Upper,
)
from probatio.markers import Undefined

if TYPE_CHECKING:
    from probatio._protocols import EncodeAsHook


class _CustomSchema(Schema):
    """A Schema subclass, to check the methods that return ``type(self)``."""


@dataclass
class _User:
    """A dataclass, for the schemas that derive their result type from one."""

    name: str


class _Config(TypedDict):
    """A TypedDict, for the schemas that derive their result type from one."""

    host: str


def _validate_user(schema: Schema[_User], data: Any) -> _User:
    """Take any schema promising a ``_User``, the way a caller's helper would."""
    return schema(data)


def _describe(schema: Schema) -> Schema:
    """Take and return a bare ``Schema``, which must not need a type argument."""
    return schema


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


def test_a_plain_schema_returns_any() -> None:
    """An unparameterized Schema is a ``Schema[Any]``, and its call returns ``Any``."""
    schema = assert_type(Schema(int), Schema[Any])

    assert assert_type(schema(5), Any) == 5


def test_a_parameterized_schema_returns_its_type() -> None:
    """``Schema[int](...)`` and an annotated ``Schema`` both type the call result."""
    explicit = Schema[int](int)
    annotated: Schema[int] = Schema(int)

    assert assert_type(explicit(5), int) == 5
    assert assert_type(annotated(5), int) == 5


def test_a_schema_is_covariant_in_its_result() -> None:
    """A ``Schema[bool]`` is accepted where a ``Schema[int]`` is expected."""
    wider: Schema[int] = Schema[bool](bool)

    assert wider(True) is True


def test_derived_schemas_are_schemas_of_their_type() -> None:
    """DataclassSchema and TypedDictSchema of ``C`` are each a ``Schema[C]``."""
    users: Schema[_User] = DataclassSchema(_User)
    configs: Schema[_Config] = TypedDictSchema(_Config)

    assert assert_type(users({"name": "a"}), _User) == _User("a")
    assert assert_type(configs({"host": "a"}), _Config) == {"host": "a"}
    assert _validate_user(DataclassSchema(_User), {"name": "a"}) == _User("a")
    assert _validate_user(Schema[_User](_User), _User("a")) == _User("a")


def test_extend_keeps_the_class_and_its_type_argument() -> None:
    """``extend`` is typed as ``Self``: a plain Schema stays ``Schema[Any]``."""
    plain = assert_type(Schema({"a": int}).extend({"b": str}), Schema[Any])
    promised = Schema[dict[str, Any]]({"a": int})

    assert_type(promised.extend({"b": str}), Schema[dict[str, Any]])
    assert plain({"a": 1, "b": "c"}) == {"a": 1, "b": "c"}


def test_a_bare_schema_annotation_needs_no_type_argument() -> None:
    """A bare ``Schema`` annotation type-checks under ``mypy --strict``."""
    schema = Schema(int)

    assert _describe(schema) is schema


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


def test_ensure_list_without_an_item_schema_keeps_the_element_type() -> None:
    """``EnsureList()`` hands back the element type that went in, as it always did."""
    wrap = EnsureList()

    assert assert_type(wrap(None), list[Any]) == []
    assert assert_type(wrap([1, 2]), list[int]) == [1, 2]
    assert assert_type(wrap("a"), list[str]) == ["a"]


def test_ensure_list_with_an_item_schema_returns_what_the_item_promises() -> None:
    """``EnsureList(item)`` returns a list of what the item schema produces."""
    numbers = assert_type(EnsureList(Coerce(int)), EnsureList[int])

    assert assert_type(numbers("1"), list[int]) == [1]
    assert assert_type(numbers(["1", "2"]), list[int]) == [1, 2]
    assert assert_type(EnsureList(str)(["a"]), list[str]) == ["a"]


def test_ensure_list_needs_no_type_argument() -> None:
    """A bare ``EnsureList`` annotation takes either form under ``mypy --strict``."""
    wrap: EnsureList = EnsureList()
    numbers: EnsureList = EnsureList(int)

    assert wrap(1) == [1]
    assert numbers(1) == [1]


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


class _StoredDescription:
    """A validator describing itself with a plain class attribute."""

    __probatio_encode_as__: Any = int


class _ComputedDescription:
    """A validator describing itself with a read-only property."""

    @property
    def __probatio_encode_as__(self) -> Any:
        """Return the schema this validator renders as."""
        return All(int, Range(min=1))


def test_encode_as_hook_takes_an_attribute_or_a_read_only_property() -> None:
    """Both a stored attribute and a read-only property satisfy ``EncodeAsHook``."""
    stored: EncodeAsHook = _StoredDescription()
    computed: EncodeAsHook = _ComputedDescription()

    assert stored.__probatio_encode_as__ is int
    assert probatio.to_json_schema(computed) == {"type": "integer", "minimum": 1}
