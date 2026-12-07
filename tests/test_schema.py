"""Tests for the Schema compile-and-call core."""

from __future__ import annotations

import copy
import pickle
import typing
from typing import Any

import pytest

from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    All,
    Coerce,
    Invalid,
    MultipleInvalid,
    Optional,
    Range,
    Required,
    Schema,
    Self,
)
from probatio import Any as AnyOf
from probatio.error import ScalarInvalid, TypeInvalid, ValueInvalid
from probatio.schema import compile_schema


def test_type_schema_accepts_matching_type() -> None:
    """A type schema returns the value unchanged when the type matches."""
    assert Schema(int)(3) == 3


def test_type_schema_rejects_wrong_type() -> None:
    """A type mismatch raises MultipleInvalid wrapping a TypeInvalid."""
    schema = Schema(int)

    with pytest.raises(MultipleInvalid) as caught:
        schema("nope")

    (error,) = caught.value.errors
    assert isinstance(error, TypeInvalid)
    assert error.msg == "expected int"
    assert error.path == []


def test_single_error_is_still_catchable_as_invalid() -> None:
    """MultipleInvalid is an Invalid, so a single except clause catches both."""
    with pytest.raises(Invalid):
        Schema(int)("nope")


def test_literal_schema_matches_by_equality() -> None:
    """A literal schema accepts only the equal value."""
    assert Schema("on")("on") == "on"
    assert Schema(42)(42) == 42


def test_literal_schema_rejects_other_values() -> None:
    """A non-equal value against a literal raises a ScalarInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema("on")("off")
    assert isinstance(caught.value.errors[0], ScalarInvalid)


def test_callable_validator_transforms_value() -> None:
    """A callable schema returns whatever the callable returns."""
    assert Schema(str.strip)("  hi  ") == "hi"


def test_callable_validator_value_error_becomes_invalid() -> None:
    """A callable raising ValueError is normalized to ValueInvalid."""

    def must_parse(value: str) -> int:
        return int(value)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(must_parse)("not-a-number")

    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_callable_value_error_message_is_preserved() -> None:
    """The ValueError reason is carried into the message (issue #417)."""

    def needs_timezone(_value: str) -> str:
        message = "datetime doesn't contain timezone info"
        raise ValueError(message)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(needs_timezone)("2020-01-01")

    assert (
        caught.value.errors[0].error_message
        == "not a valid value: datetime doesn't contain timezone info"
    )


def test_callable_value_error_without_message_stays_generic() -> None:
    """A ValueError with no message keeps the bare 'not a valid value'."""

    def reject(_value: object) -> object:
        raise ValueError

    with pytest.raises(MultipleInvalid) as caught:
        Schema(reject)("x")

    assert caught.value.errors[0].error_message == "not a valid value"


def test_callable_validator_invalid_propagates() -> None:
    """An Invalid raised by a callable propagates with its own message."""

    def reject(_value: object) -> object:
        message = "always wrong"
        raise Invalid(message)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(reject)("anything")

    assert caught.value.errors[0].msg == "always wrong"


def test_nested_schema_is_used_as_a_validator() -> None:
    """A Schema used inside a Schema validates through the same machinery."""
    assert Schema(Schema(int))(7) == 7


def test_schema_exposes_its_raw_definition() -> None:
    """Schema.schema keeps the raw definition for introspection."""
    assert Schema(int).schema is int


def test_schemas_compare_equal_by_definition() -> None:
    """Two schemas are equal when their definitions match, order aside."""
    assert Schema("foo") == Schema("foo")
    assert Schema({"foo": 1, "bar": 2}) == Schema({"bar": 2, "foo": 1})
    assert Schema(["a", "b"]) == Schema(["a", "b"])
    assert (Schema(["a"]) != Schema(["a"])) is False


def test_a_schema_is_not_equal_to_a_non_schema() -> None:
    """A Schema never compares equal to a bare value, and is unhashable."""
    assert (Schema("foo") == "foo") is False
    assert (Schema("foo") != "foo") is True
    with pytest.raises(TypeError):
        hash(Schema(int))


def test_infer_builds_a_schema_from_scalar_data() -> None:
    """Schema.infer maps a scalar (or empty container) to its type."""
    assert Schema.infer("foo") == Schema(str)
    assert Schema.infer(True) == Schema(bool)
    assert Schema.infer(42) == Schema(int)
    assert Schema.infer(3.14) == Schema(float)
    assert Schema.infer({}) == Schema(dict)
    assert Schema.infer([]) == Schema(list)


def test_infer_builds_a_schema_from_nested_data() -> None:
    """Schema.infer recurses into mappings and lists."""
    inferred = Schema.infer({"a": {"b": "c"}, "nums": [1, 2.0]})
    assert inferred == Schema(
        {Required("a"): {Required("b"): str}, Required("nums"): [int, float]}
    )


def test_infer_passes_keyword_arguments_through() -> None:
    """Schema.infer forwards required/extra to the built Schema."""
    schema = Schema.infer({"name": "x"}, required=False, extra=True)
    assert schema({"extra": 1}) == {"extra": 1}
    with pytest.raises(MultipleInvalid):
        schema({"name": 42})


def test_str_delegates_to_the_inner_schema() -> None:
    """str(Schema(x)) reads as str(x), matching voluptuous, not the object repr."""
    assert str(Schema({"a": int})) == "{'a': <class 'int'>}"
    assert str(Schema([int])) == "[<class 'int'>]"
    assert str(Schema(int)) == "<class 'int'>"


def test_str_lets_a_leading_brace_or_bracket_classify_the_schema() -> None:
    """The rendered string starts with { for a dict schema and [ for a list one.

    Home Assistant's config classifier reads exactly that to tell dict- from
    list-based config, so the delegation has to surface the wrapped container.
    """
    assert str(Schema({"a": int})).startswith("{")
    assert str(Schema([int])).startswith("[")


def test_repr_mirrors_voluptuous_with_extra_and_required() -> None:
    """repr(Schema) shows the inner schema, the extra policy name, and required."""
    rendered = repr(Schema({"a": int}, extra=ALLOW_EXTRA))
    assert rendered.startswith(
        "<Schema({'a': <class 'int'>}, extra=ALLOW_EXTRA, required=False) object at 0x"
    )
    assert rendered.endswith(">")


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        (lambda _key: 0, TypeError),
        (None, TypeError),
        ("x", ValueError),
    ],
    ids=["callable", "None", "not a number"],
)
def test_an_extra_no_policy_is_made_of_fails_where_it_is_written(
    extra: Any, error: type[Exception]
) -> None:
    """``extra`` goes through ``int()`` at construction, raising what voluptuous raises."""
    with pytest.raises(error):
        Schema({"a": int}, extra=extra)


@pytest.mark.parametrize(
    ("extra", "error"),
    [(lambda _key: 0, TypeError), ("x", ValueError)],
    ids=["callable", "not a number"],
)
def test_extend_reads_extra_like_the_constructor(
    extra: Any, error: type[Exception]
) -> None:
    """``extend`` refuses what the constructor refuses; its ``None`` means inherit."""
    with pytest.raises(error):
        Schema({"a": int}).extend({"b": int}, extra=extra)
    assert Schema({"a": int}, extra=ALLOW_EXTRA).extend({}, extra=None).extra == 1


def test_extend_compares_a_schema_extension_by_the_policy_extra_names() -> None:
    """An ``ALLOW_EXTRA`` extension merges into a result built with ``extra="1"``."""
    extension = Schema({"b": int}, extra=ALLOW_EXTRA)

    extended = Schema({"a": int}).extend(extension, extra="1")

    assert extended({"a": 1, "b": 2, "c": 3}) == {"a": 1, "b": 2, "c": 3}


@pytest.mark.parametrize(
    ("extra", "policy"),
    [
        (True, ALLOW_EXTRA),
        (False, PREVENT_EXTRA),
        ("1", ALLOW_EXTRA),
        (2.7, REMOVE_EXTRA),
        (5, 5),
        (-1, -1),
    ],
)
def test_extra_is_read_as_the_int_it_converts_to(extra: Any, policy: int) -> None:
    """``True`` and ``"1"`` mean ``ALLOW_EXTRA``, and the schema keeps the int."""
    schema = Schema({"a": int}, extra=extra)

    assert schema.extra == policy
    assert type(schema.extra) is int
    assert Schema({"a": int}).extend({}, extra=extra).extra == policy


@pytest.mark.parametrize("extra", [5, -1, "7"])
def test_an_extra_naming_no_policy_rejects_unknown_keys(extra: Any) -> None:
    """An int outside the three policies rejects an unknown key, like voluptuous."""
    schema = Schema({"a": int}, extra=extra)

    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid):
        schema({"a": 1, "b": 2})


def test_an_extra_string_allows_unknown_keys_in_a_nested_mapping() -> None:
    """``extra="1"`` reaches a nested mapping as the ``ALLOW_EXTRA`` it means."""
    schema = Schema({"a": AnyOf({"x": int})}, extra="1")

    assert schema({"a": {"x": 1, "y": 2}}) == {"a": {"x": 1, "y": 2}}


def test_a_schema_can_be_parameterized_at_runtime() -> None:
    """``Schema[int]`` subscripts at runtime and builds a plain ``Schema``."""
    schema = Schema[int](int)

    assert type(schema) is Schema
    assert schema(5) == 5
    with pytest.raises(MultipleInvalid):
        schema("five")


def test_a_generic_subclass_keeps_its_own_subscription() -> None:
    """A Schema subclass with type parameters still counts and substitutes them."""

    class Pair[First, Second](Schema[First]):
        """Declare two parameters, only one of them the result."""

    with pytest.raises(TypeError, match="Too many arguments"):
        Pair[int, str, bytes]  # type: ignore[misc]

    assert typing.get_args(Pair[int, str]) == (int, str)
    assert Pair[int, typing.TypeVar("T")][str] == Pair[int, str]


def test_a_parameterized_schema_reprs_and_compares_like_a_plain_one() -> None:
    """The type argument leaves repr, str, and equality as they were."""
    promised = Schema[int](int)
    plain = Schema(int)

    assert repr(promised).split(" object at ")[0] == repr(plain).split(" object at ")[0]
    assert str(promised) == str(plain)
    assert promised == plain


def test_a_parameterized_schema_copies_and_pickles() -> None:
    """copy, deepcopy, and a pickle round trip keep a parameterized schema working."""
    schema = Schema[int](int)

    for clone in (
        copy.copy(schema),
        copy.deepcopy(schema),
        pickle.loads(pickle.dumps(schema)),  # noqa: S301 - our own bytes
    ):
        assert clone == schema
        assert clone(5) == 5


def test_a_parameterized_mapping_schema_validates_on_both_engines() -> None:
    """A parameterized mapping schema validates interpreted, compiled, and nested."""
    interpreted = Schema[dict[str, int]]({"port": int}, compile=False)
    compiled = Schema[dict[str, int]]({"port": int}, compile=True)
    outer = Schema({"server": interpreted})

    assert interpreted({"port": 80}) == {"port": 80}
    assert compiled({"port": 80}) == {"port": 80}
    assert outer({"server": {"port": 80}}) == {"server": {"port": 80}}
    with pytest.raises(MultipleInvalid):
        compiled({"port": "eighty"})


def test_a_subclass_of_a_parameterized_schema_validates() -> None:
    """A class deriving from ``Schema[int]`` is a working Schema subclass."""

    class ConfigSchema(Schema[dict[str, Any]]):
        """Promise a dict, through the class rather than the instance."""

    schema = ConfigSchema({"port": int})
    extended = schema.extend({"host": str})

    assert isinstance(schema, Schema)
    assert schema({"port": 80}) == {"port": 80}
    assert type(extended) is ConfigSchema
    assert extended({"port": 80, "host": "a"}) == {"port": 80, "host": "a"}


def test_composed_schema_matches_the_inline_form() -> None:
    """A nested Schema value validates and errors exactly like the inline dict.

    Composition compiles to a direct delegation to the inner engine (skipping the
    callable guard and the inner ``__call__``), so this pins that the observable
    behavior did not move: same output, same error type, message, and path.
    """
    inner = Schema({Required("value"): int})
    composed = Schema({Required("data"): inner})
    inline = Schema({Required("data"): {Required("value"): int}})

    payload = {"data": {"value": 1}}
    assert composed(payload) == inline(payload) == payload

    for bad in ({"data": {"value": "no"}}, {"data": 42}, {"data": {}}):
        with pytest.raises(MultipleInvalid) as caught_composed:
            composed(bad)
        with pytest.raises(MultipleInvalid) as caught_inline:
            inline(bad)
        (composed_error,) = caught_composed.value.errors
        (inline_error,) = caught_inline.value.errors
        assert type(composed_error) is type(inline_error)
        assert composed_error.msg == inline_error.msg
        assert composed_error.path == inline_error.path


def test_nested_schema_subclass_runs_its_overridden_call() -> None:
    """A nested Schema subclass keeps running its own __call__ (issue #350).

    Composition normally delegates straight to the inner engine, which would skip
    an overridden ``__call__`` and silently drop whatever it does. voluptuous
    compiles a nested Schema as a plain callable, so the override runs in every
    position; this pins that it does here too, nested and direct.
    """

    class Defaulting(Schema):
        """Fill in a missing key once the wrapped schema has validated."""

        def __call__(self, data: Any) -> Any:
            """Validate, then default the icon key."""
            result = super().__call__(data)
            result.setdefault("icon", None)
            return result

    inner = Defaulting({Required("name"): str})
    payload = {"name": "Lamp"}
    expected = {"name": "Lamp", "icon": None}

    assert inner(dict(payload)) == expected
    assert Schema({Required("device"): inner})({"device": dict(payload)}) == {
        "device": expected
    }
    assert Schema([inner])([dict(payload)]) == [expected]

    with pytest.raises(MultipleInvalid) as caught:
        Schema({Required("device"): inner})({"device": {"name": 5}})
    (error,) = caught.value.errors
    assert error.path == ["device", "name"]


def test_combinator_branch_schema_keeps_its_branch_error() -> None:
    """An Any(Schema(int), ...) miss surfaces the branch error, like voluptuous.

    Inside a combinator a Schema branch keeps the wrapper (it is not unwrapped to
    the raw engine): the branch's own error ("expected int") is what voluptuous
    reports on a miss, not the combined "expected int or float" label.
    """
    schema = Schema(AnyOf(Schema(int), float))

    with pytest.raises(MultipleInvalid) as caught:
        schema("nope")

    (error,) = caught.value.errors
    assert isinstance(error, TypeInvalid)
    assert error.msg == "expected int"


def test_composed_self_referential_schema_still_recurses() -> None:
    """A Self-using Schema nested as a value keeps resolving its own recursion."""
    inner = Schema({Required("name"): str, Optional("child"): Self})
    outer = Schema({Required("tree"): inner})

    payload = {"tree": {"name": "a", "child": {"name": "b"}}}
    assert outer(payload) == payload

    with pytest.raises(MultipleInvalid) as caught:
        outer({"tree": {"name": "a", "child": {"name": 1}}})
    (error,) = caught.value.errors
    assert error.path == ["tree", "child", "name"]


def _counting_schema_builds(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record every ``Schema`` built from here on, by what it was built from."""
    built: list[object] = []
    original = Schema.__init__

    def recording(
        self: Schema, schema: object, *args: object, **kwargs: object
    ) -> None:
        """Note the declaration, then build as usual."""
        built.append(schema)
        original(self, schema, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Schema, "__init__", recording)
    return built


def test_a_combinator_builds_no_schema_for_its_leaf_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A type, a literal and a validator branch compile without a ``Schema`` each."""
    built = _counting_schema_builds(monkeypatch)

    All(int, Range(min=0, max=9))
    AnyOf("on", "off", None, str)

    assert built == []


def test_a_combinator_still_builds_a_schema_for_a_structured_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mapping or a sequence branch can hold a ``Self``, so it gets its ``Schema``."""
    built = _counting_schema_builds(monkeypatch)
    mapping = {"a": int}
    sequence = [str]

    AnyOf(mapping, sequence, int)

    assert built == [mapping, sequence]


@pytest.mark.eager_interpreted(reason="reads the interpreted validator off the schema")
@pytest.mark.parametrize(
    "leaf",
    [int, None, "on", 5, Range(min=0, max=9), Coerce(int), lambda value: value],
    ids=["type", "none", "string", "number", "range", "coerce", "callable"],
)
@pytest.mark.parametrize("value", [1, "on", 5, None, 42, "x", 1.5])
def test_a_leaf_branch_validates_like_a_schema_of_that_leaf(
    leaf: object, value: object
) -> None:
    """The branch a combinator compiles agrees with ``Schema(leaf)`` on every value."""

    def outcome(validate: object) -> tuple[str, object]:
        """The result of one validation, or the error it raised."""
        try:
            return ("ok", validate(value))  # type: ignore[operator]
        except Invalid as error:
            return ("error", str(error))

    assert outcome(compile_schema(leaf)) == outcome(Schema(leaf)._compiled)
