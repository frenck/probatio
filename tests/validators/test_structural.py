"""Tests for ExactSequence, Unique, Maybe, and Msg."""

from __future__ import annotations

from collections import namedtuple
from collections.abc import Callable, Collection, Iterable, Iterator
from decimal import Decimal
from typing import (
    Any,
    NoReturn,
    Self,
    get_args,
    get_origin,
    get_overloads,
    get_type_hints,
)

import pytest

from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    All,
    Coerce,
    Dedupe,
    EnsureList,
    ExactSequence,
    First,
    Join,
    Last,
    Maybe,
    Msg,
    MultipleInvalid,
    Optional,
    Range,
    Remove,
    Schema,
    SchemaError,
    Set,
    Sort,
    Sorted,
    Split,
    Unique,
    Unordered,
    Without,
)
from probatio import Any as AnyValidator
from probatio import Self as SelfMarker
from probatio.error import ExactSequenceInvalid, Invalid, TypeInvalid, ValueInvalid


def _mentions(annotation: Any, type_param: Any) -> bool:
    """Report whether a type parameter appears anywhere inside an annotation."""
    if annotation is type_param:
        return True
    return any(_mentions(argument, type_param) for argument in get_args(annotation))


def test_exact_sequence_matches_positionally() -> None:
    """ExactSequence validates each position against its own schema."""
    assert Schema(ExactSequence([int, str]))([1, "a"]) == [1, "a"]


def test_exact_sequence_rejects_wrong_length() -> None:
    """A sequence of the wrong length is rejected."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(ExactSequence([int, str]))([1])
    assert isinstance(caught.value.errors[0], ExactSequenceInvalid)


def test_exact_sequence_keeps_the_type() -> None:
    """A tuple in yields a tuple out."""
    result = Schema(ExactSequence([int, int]))((1, 2))
    assert result == (1, 2)
    assert isinstance(result, tuple)


def test_exact_sequence_rebuilds_a_namedtuple() -> None:
    """A namedtuple is rebuilt with positional fields, not leaked as a TypeError.

    ``Point(result)`` would pass the list as a single field; a namedtuple needs its
    fields spread positionally.
    """
    point = namedtuple("Point", "x y")  # noqa: PYI024 - a runtime namedtuple fixture

    result = Schema(ExactSequence([int, int]))(point(1, 2))

    assert result == point(1, 2)
    assert isinstance(result, point)


def test_exact_sequence_falls_back_when_a_subclass_cannot_rebuild() -> None:
    """A list/tuple subclass with a non-(iterable) constructor rebuilds to the base type."""

    class TaggedList(list):
        def __init__(self, items: object, tag: object) -> None:
            super().__init__(items)  # type: ignore[arg-type]
            self.tag = tag

    class Pair(tuple):
        __slots__ = ()

        def __new__(cls, a: object, b: object) -> Self:
            return super().__new__(cls, (a, b))

    from_list = Schema(ExactSequence([int]))(TaggedList([1], "x"))
    assert from_list == [1]
    assert type(from_list) is list

    from_tuple = Schema(ExactSequence([int, int]))(Pair(1, 2))
    assert from_tuple == (1, 2)
    assert type(from_tuple) is tuple


def test_exact_sequence_item_error_has_index() -> None:
    """A bad item reports its index in the path."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(ExactSequence([int, str]))([1, 2])
    assert caught.value.errors[0].path == [1]


def test_unique_accepts_distinct_items() -> None:
    """Unique passes a list with no duplicates."""
    assert Schema(Unique())([1, 2, 3]) == [1, 2, 3]


def test_unique_rejects_duplicates() -> None:
    """Unique rejects a list containing a duplicate."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())([1, 2, 1])
    assert isinstance(caught.value.errors[0], Invalid)


def test_unique_lists_the_duplicates() -> None:
    """The duplicate-items message names the offending value."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())([1, 1, 2])
    assert caught.value.errors[0].error_message == "contains duplicate items: [1]"


def test_unique_caps_a_huge_duplicate_in_the_message() -> None:
    """A multi-megabyte duplicate is cut short in the message, but kept whole in placeholders."""
    huge = "x" * 2_000_000
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())([huge, huge])

    error = caught.value.errors[0]
    assert len(error.error_message) < 600
    assert error.error_message.endswith("...]")
    assert error.placeholders == {"items": [huge]}


def test_unique_reports_unhashable_as_type_error() -> None:
    """An unhashable element is a TypeInvalid, not a leaked TypeError."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())([{1, 2}, {3, 4}])
    assert isinstance(caught.value.errors[0], TypeInvalid)


def test_set_converts_a_list() -> None:
    """Set turns an iterable into a set, dropping duplicates."""
    assert Schema(Set())([1, 2, 2]) == {1, 2}


def test_set_rejects_unhashable_items() -> None:
    """A list of unhashable items cannot become a set."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Set())([{1, 2}])
    assert isinstance(caught.value.errors[0], TypeInvalid)


def test_unordered_matches_in_any_order() -> None:
    """Unordered accepts the items in any order against the validators."""
    assert Schema(Unordered([str, int]))([1, "a"]) == [1, "a"]
    assert Schema(Unordered([str, int]))(["a", 1]) == ["a", 1]


def test_unordered_rejects_a_non_sequence() -> None:
    """A value that is not a list or tuple is rejected."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([str, int]))("ab")
    assert caught.value.errors[0].error_message == "expected a sequence"


def test_unordered_rejects_a_length_mismatch() -> None:
    """The sequence length must equal the validator count."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([str, int]))([1])
    assert caught.value.errors[0].error_message == "expected a sequence of 2 items"


def test_unordered_reports_one_unmatched_element() -> None:
    """A single unmatched element names its index in the message."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([str, int]))([1, 2])
    assert (
        "item 1 (2) does not match any validator"
        in caught.value.errors[0].error_message
    )


def test_unordered_quotes_an_ordinary_string_item_bare() -> None:
    """An ordinary string item is quoted as is, without repr quotes."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))(["abc", 1])
    assert caught.value.errors[0].error_message == (
        "item 0 (abc) does not match any validator"
    )


def test_unordered_escapes_control_characters_in_an_item() -> None:
    """A newline, an ESC, or a bidi override in an item is escaped in the message."""
    item = "a\nb\x1b[31m\u202e"
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))([item, 1])

    error = caught.value.errors[0]
    assert error.error_message == (
        "item 0 (a\\nb\\x1b[31m\\u202e) does not match any validator"
    )
    assert error.placeholders["item"] == item


def test_unordered_caps_a_list_item_as_one_value() -> None:
    """An item that is a list of long strings takes one value's worth of the message."""
    item = ["x" * 400] * 30
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))([item, 1])

    assert len(caught.value.errors[0].error_message) < 600


def test_unordered_quotes_a_list_subclass_item_without_iterating_it() -> None:
    """An item whose own __iter__ and __repr__ raise still renders, read as a list."""

    class _RefusesIteration(list[int]):
        def __iter__(self) -> NoReturn:
            message = "no iterating"
            raise RuntimeError(message)

        def __repr__(self) -> NoReturn:
            message = "no printing"
            raise RuntimeError(message)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))([_RefusesIteration(), 1])
    assert caught.value.errors[0].error_message == (
        "item 0 ([]) does not match any validator"
    )


def test_unique_escapes_what_a_duplicate_repr_hands_back() -> None:
    """Control characters from a duplicate's own __repr__ are escaped in the message."""

    class _LoudRepr:
        def __repr__(self) -> str:
            return "a\nb\x1b[31m"

        def __hash__(self) -> int:
            return 1

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _LoudRepr)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())([_LoudRepr(), _LoudRepr()])
    assert caught.value.errors[0].error_message == (
        "contains duplicate items: [a\\nb\\x1b[31m]"
    )


def test_unordered_quotes_an_item_whose_text_is_a_str_subclass() -> None:
    """Text handed back as a str subclass is quoted without running its methods."""

    class _RefusesLen(str):
        __slots__ = ()

        def __len__(self) -> NoReturn:
            message = "no measuring"
            raise RuntimeError(message)

    class _Item:
        def __str__(self) -> str:
            return _RefusesLen("abc")

    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))([_Item(), 1])
    assert caught.value.errors[0].error_message == (
        "item 0 (abc) does not match any validator"
    )


class _PlainListSubclass(list[Any]):
    """A list subclass that overrides nothing."""


@pytest.mark.parametrize("list_type", [list, _PlainListSubclass])
def test_unordered_renders_only_the_listed_members_of_a_long_list_item(
    list_type: type[list[Any]],
) -> None:
    """A long list as the rejected item has only its first members rendered."""
    rendered: list[int] = []

    class _Counted:
        def __repr__(self) -> str:
            rendered.append(1)
            return "x"

    item = list_type(_Counted() for _ in range(1000))
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))([item, 1])

    message = caught.value.errors[0].error_message
    assert message.startswith("item 0 ([x, x, ")
    assert len(rendered) < 100


def test_unordered_caps_a_huge_item_in_the_message() -> None:
    """A multi-megabyte item is cut short in the message, but kept whole in placeholders."""
    huge = "x" * 2_000_000
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([int, int]))([huge, 1])

    error = caught.value.errors[0]
    assert len(error.error_message) < 600
    assert error.placeholders["item"] == huge


def test_unordered_reports_several_unmatched_elements() -> None:
    """Several unmatched elements each get their own error."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unordered([str, str]))([1, 2])
    assert len(caught.value.errors) == 2


def test_maybe_allows_none() -> None:
    """Maybe lets None through and otherwise validates."""
    assert Schema(Maybe(int))(None) is None
    assert Schema(Maybe(int))(5) == 5


def test_maybe_rejects_a_bad_non_none_value() -> None:
    """A non-None value still has to satisfy the wrapped validator."""
    with pytest.raises(MultipleInvalid):
        Schema(Maybe(int))("x")


def test_maybe_custom_message() -> None:
    """A msg on Maybe replaces the failure message for non-None values."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Maybe(int, msg="optional whole number"))("x")
    assert caught.value.errors[0].error_message == "optional whole number"


def test_allow_extra_propagates_into_a_mapping_inside_maybe() -> None:
    """ALLOW_EXTRA reaches a dict schema inside Maybe, as it does inside Any."""
    schema = Schema({"device": Maybe({"name": str})}, extra=ALLOW_EXTRA)

    assert schema({"device": {"name": "Lamp", "area": "Hall"}, "other": 1}) == {
        "device": {"name": "Lamp", "area": "Hall"},
        "other": 1,
    }
    assert schema({"device": None}) == {"device": None}


def test_remove_extra_propagates_into_a_mapping_inside_maybe() -> None:
    """REMOVE_EXTRA drops the unknown keys of a dict schema inside Maybe."""
    schema = Schema({"device": Maybe({"name": str})}, extra=REMOVE_EXTRA)
    assert schema({"device": {"name": "Lamp", "area": "Hall"}}) == {
        "device": {"name": "Lamp"}
    }


_DEVICE = {"name": "Lamp", "area": "Hall"}


@pytest.mark.parametrize(
    ("wrapped", "value"),
    [
        (Maybe([{"name": str}]), [_DEVICE]),
        (Maybe(AnyValidator({"name": str}, str)), _DEVICE),
        (Maybe(Maybe({"name": str})), _DEVICE),
        (AnyValidator(str, Maybe({"name": str})), _DEVICE),
        (All(Maybe({"name": str})), _DEVICE),
        ([Maybe({"name": str})], [_DEVICE, None]),
    ],
    ids=["a list", "an Any", "a Maybe", "in an Any", "in an All", "in a list"],
)
def test_the_extra_policy_passes_through_maybe_in_both_directions(
    wrapped: object, value: object
) -> None:
    """The policy reaches a mapping through a Maybe, and a Maybe through a combinator."""
    schema = Schema({"device": wrapped}, extra=ALLOW_EXTRA)
    assert schema({"device": value}) == {"device": value}


def test_a_mapping_inside_maybe_still_rejects_extra_keys_by_default() -> None:
    """With the default PREVENT_EXTRA, an unknown key inside Maybe still rejects."""
    with pytest.raises(MultipleInvalid):
        Schema({"device": Maybe({"name": str})})(
            {"device": {"name": "Lamp", "area": 1}}
        )


def test_extra_rebind_does_not_change_a_shared_maybe() -> None:
    """Wrapping a Maybe with ALLOW_EXTRA must not change it for another schema."""
    shared = Maybe({"name": str})
    assert Schema(shared, extra=ALLOW_EXTRA)({"name": "Lamp", "area": "Hall"}) == {
        "name": "Lamp",
        "area": "Hall",
    }

    with pytest.raises(Invalid):
        shared({"name": "Lamp", "area": "Hall"})


@pytest.mark.parametrize("policy", [PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize("validator_class", [All, Maybe], ids=["All", "Maybe"])
def test_a_validator_class_as_a_branch_is_a_plain_type_check(
    validator_class: type, policy: int
) -> None:
    """A validator class used as a schema holds no mapping for the policy to reach."""
    schema = Schema({"device": AnyValidator(validator_class, str)}, extra=policy)
    assert schema({"device": "Lamp"}) == {"device": "Lamp"}


def test_a_schema_inside_maybe_keeps_its_own_extra_policy() -> None:
    """An explicit Schema is compiled under its own policy, inside Maybe as elsewhere."""
    schema = Schema({"device": Maybe(Schema({"name": str}))}, extra=ALLOW_EXTRA)
    with pytest.raises(MultipleInvalid):
        schema({"device": {"name": "Lamp", "area": "Hall"}})


@pytest.mark.parametrize("wrapper", [Maybe, Msg], ids=lambda cls: cls.__name__)
def test_a_wrapper_carries_the_wrapped_validators_type(wrapper: type) -> None:
    """Maybe and Msg are generic in whatever the validator they wrap produces."""
    (type_param,) = wrapper.__type_params__
    # ``Callable`` is imported for typing only, and the parameter is scoped to the
    # class, so resolving the annotations needs both in the local namespace.
    namespace = {"Callable": Callable, type_param.__name__: type_param}

    # The first overload binds the parameter from a callable schema; the second
    # covers a schema that says nothing about its output, such as a mapping.
    binds_output, says_nothing = get_overloads(wrapper.__init__)
    assert _mentions(
        get_type_hints(binds_output, localns=namespace)["validator"], type_param
    )
    assert get_args(get_type_hints(says_nothing, localns=namespace)["self"]) == (Any,)

    returned = get_type_hints(wrapper.__call__, localns=namespace)["return"]
    if wrapper is Maybe:
        # None is always allowed, so it joins whatever the validator produces.
        assert get_args(returned) == (type_param, type(None))
    else:
        assert returned is type_param


def test_msg_replaces_the_error_message() -> None:
    """Msg overrides the failure message of its validator."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Msg(int, "must be a whole number"))("x")
    assert caught.value.errors[0].error_message == "must be a whole number"


def test_unique_reports_duplicates_as_a_value_error() -> None:
    """Unique's duplicate error is a ValueInvalid, so it carries the value code."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())([1, 1])
    error = caught.value.errors[0]
    assert isinstance(error, ValueInvalid)
    assert error.code == "value"


def test_unique_fails_cleanly_on_non_iterable() -> None:
    """Unique reports Invalid, not a raw TypeError, on a non-iterable value."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())(5)
    assert isinstance(caught.value.errors[0], Invalid)


def test_unique_handles_a_generator_without_leaking() -> None:
    """Unique on an unsized iterable (a generator) does not leak a TypeError."""

    def gen_dupe() -> object:
        yield 1
        yield 1

    with pytest.raises(MultipleInvalid) as caught:
        Schema(Unique())(gen_dupe())
    assert isinstance(caught.value.errors[0], Invalid)

    def gen_ok() -> object:
        yield 1
        yield 2

    # A unique generator passes (materialized to a list so the result is usable).
    assert Schema(Unique())(gen_ok()) == [1, 2]


def test_unique_keeps_the_collection_type() -> None:
    """Unique overloads __call__ so a caller keeps the type it handed in."""
    sized_case, iterator_case, fallback_case = (
        # A type parameter is scoped to its own overload, and the collection
        # protocols are imported only for typing, so resolving the annotations
        # needs both in the local namespace.
        get_type_hints(
            overload,
            localns={
                "Collection": Collection,
                "Iterator": Iterator,
                **{param.__name__: param for param in overload.__type_params__},
            },
        )
        for overload in get_overloads(Unique.__call__)
    )

    # A collection is handed back as it came, down to its own type.
    assert sized_case["value"] is sized_case["return"]
    # An iterator has no length, so it is materialized: the item type survives.
    assert get_args(iterator_case["value"])[0] is get_args(iterator_case["return"])[0]
    assert iterator_case["return"].__origin__ is list
    # Anything else still type-checks, and still fails cleanly at runtime.
    assert fallback_case == {"value": Any, "return": Any}


def test_ensure_list_wraps_a_scalar() -> None:
    """EnsureList wraps a scalar into a single-item list."""
    assert Schema(EnsureList())("x") == ["x"]


def test_ensure_list_passes_a_list_through() -> None:
    """An existing list is returned unchanged."""
    assert Schema(EnsureList())([1, 2]) == [1, 2]


def test_ensure_list_turns_none_into_empty() -> None:
    """None becomes an empty list."""
    assert Schema(EnsureList())(None) == []


def test_ensure_list_keeps_the_element_type() -> None:
    """EnsureList overloads __call__ so a caller keeps its element type."""
    none_case, list_case, union_case, item_case = (
        # A type parameter is scoped to its own overload, so resolving the
        # annotations needs it in the local namespace.
        get_type_hints(
            overload,
            localns={param.__name__: param for param in overload.__type_params__},
        )
        for overload in get_overloads(EnsureList.__call__)
    )

    # The first three are for the form without an item schema, which hands each
    # item back as it came in.
    unchecked = none_case.pop("self")
    assert list_case.pop("self") == union_case.pop("self") == unchecked
    assert "self" not in item_case

    assert none_case == {"value": type(None), "return": list[Any]}
    # The element type that goes in is the element type that comes back out.
    assert get_args(list_case["value"])[0] is get_args(list_case["return"])[0]
    # The last overload takes the shape the validator exists to normalize: one
    # value or a list of them, both yielding a list of that element type.
    element = get_args(union_case["return"])[0]
    assert get_args(union_case["value"]) == (list[element], element)
    # With an item schema, the items are what the schema promises: the class's
    # own type parameter.
    assert get_origin(item_case["return"]) is list
    assert get_args(item_case["return"]) == EnsureList.__parameters__


def test_ensure_list_without_an_item_schema_keeps_its_default_repr() -> None:
    """EnsureList() keeps the plain object repr it always had."""
    validator = EnsureList()

    assert repr(validator) == object.__repr__(validator)


@pytest.mark.parametrize(
    "value",
    [None, [], [1, "a"], "x", 5, (1, 2), {1}, {"a": 1}],
    ids=["none", "empty", "list", "str", "int", "tuple", "set", "dict"],
)
def test_ensure_list_without_an_item_schema_is_unchanged(value: Any) -> None:
    """EnsureList() still passes a list through and wraps anything else."""
    if value is None:
        expected: Any = []
    elif isinstance(value, list):
        expected = value
    else:
        expected = [value]

    assert Schema(EnsureList())(value) == expected


def test_ensure_list_item_turns_none_into_empty() -> None:
    """With an item schema, None still becomes an empty list."""
    assert Schema(EnsureList(int))(None) == []


def test_ensure_list_item_validates_every_item_of_a_list() -> None:
    """A list has each of its items validated."""
    assert Schema(EnsureList(int))([1, 2, 3]) == [1, 2, 3]


def test_ensure_list_item_takes_an_empty_list() -> None:
    """An empty list has no items to fail."""
    assert Schema(EnsureList(int))([]) == []


def test_ensure_list_item_wraps_a_valid_scalar() -> None:
    """A lone value is validated as one item and comes back wrapped."""
    assert Schema(EnsureList(int))(5) == [5]


@pytest.mark.parametrize("value", [(1, 2), {1, 2}], ids=["tuple", "set"])
def test_ensure_list_item_takes_only_a_list_as_a_list(value: Any) -> None:
    """A tuple or a set is one value, validated as one item."""
    schema = Schema(EnsureList(object))

    assert schema(value) == [value]
    with pytest.raises(Invalid) as excinfo:
        Schema(EnsureList(int))(value)
    assert excinfo.value.path == []


def test_ensure_list_item_returns_transformed_items() -> None:
    """A transforming item schema hands back what it produced, in both forms."""
    schema = Schema(EnsureList(Coerce(int)))

    assert schema(["1", "2"]) == [1, 2]
    assert schema("3") == [3]


def test_ensure_list_item_validates_a_mapping_item() -> None:
    """A mapping item schema validates a lone mapping and a list of them."""
    schema = Schema(EnsureList({"name": str, Optional("port", default=80): int}))

    assert schema({"name": "a"}) == [{"name": "a", "port": 80}]
    assert schema([{"name": "a"}, {"name": "b", "port": 1}]) == [
        {"name": "a", "port": 80},
        {"name": "b", "port": 1},
    ]


def test_ensure_list_item_reports_each_failing_item_at_its_index() -> None:
    """Every failing item of a list is reported, each at its own index."""
    with pytest.raises(MultipleInvalid) as excinfo:
        Schema(EnsureList(int))([1, "a", 2, "b"])

    assert [error.path for error in excinfo.value.errors] == [[1], [3]]


def test_ensure_list_item_reports_a_failing_scalar_without_an_index() -> None:
    """A failing lone value is reported at its own path, not at [0]."""
    with pytest.raises(MultipleInvalid) as excinfo:
        Schema(EnsureList(int))("a")

    assert [error.path for error in excinfo.value.errors] == [[]]


def test_ensure_list_item_paths_inside_a_mapping() -> None:
    """Inside a mapping, a lone value fails at its key and a list item at its index."""
    schema = Schema({"targets": EnsureList(int)})

    with pytest.raises(MultipleInvalid) as scalar:
        schema({"targets": "x"})
    with pytest.raises(MultipleInvalid) as listed:
        schema({"targets": [1, "x"]})

    assert [error.path for error in scalar.value.errors] == [["targets"]]
    assert [error.path for error in listed.value.errors] == [["targets", 1]]


def test_ensure_list_item_paths_of_a_mapping_item() -> None:
    """A failing key in a mapping item carries the item index only for a list."""
    schema = Schema({"hosts": EnsureList({"port": int})})

    with pytest.raises(MultipleInvalid) as scalar:
        schema({"hosts": {"port": "x"}})
    with pytest.raises(MultipleInvalid) as listed:
        schema({"hosts": [{"port": 1}, {"port": "x"}]})

    assert [error.path for error in scalar.value.errors] == [["hosts", "port"]]
    assert [error.path for error in listed.value.errors] == [["hosts", 1, "port"]]


def test_ensure_list_item_paths_inside_a_list() -> None:
    """Inside a list, a lone value fails at its outer index alone."""
    schema = Schema([EnsureList(int)])

    with pytest.raises(MultipleInvalid) as scalar:
        schema([1, "x"])
    with pytest.raises(MultipleInvalid) as listed:
        schema([[1], [2, "x"]])

    assert schema([1, [2, 3], None]) == [[1], [2, 3], []]
    assert [error.path for error in scalar.value.errors] == [[1]]
    assert [error.path for error in listed.value.errors] == [[1, 1]]


def _ensure_list_outcome(schema: Any, value: Any) -> Any:
    """Reduce a validation to its result, or to the messages and paths it raised."""
    try:
        return ("ok", schema(value))
    except MultipleInvalid as exc:
        return ("err", [(error.msg, error.path) for error in exc.errors])


_ENSURE_LIST_ITEMS: list[Any] = [
    int,
    Coerce(int),
    {"a": int},
    {"a": int, Optional("b", default=1): str},
    [int],
    AnyValidator(int, "x"),
    All(int, Range(min=3)),
    Maybe(int),
    None,
    "x",
]


@pytest.mark.parametrize("item", _ENSURE_LIST_ITEMS, ids=repr)
@pytest.mark.parametrize(
    "value",
    [[], [1], [1, "x", 2.5], [{"a": "x"}, {"a": 1, "c": 2}], [[1, "x"]], [None]],
    ids=repr,
)
def test_ensure_list_item_matches_a_list_schema_on_a_list(
    item: Any, value: Any
) -> None:
    """On a list, results and errors match those of Schema([item])."""
    assert _ensure_list_outcome(
        Schema(EnsureList(item)), value
    ) == _ensure_list_outcome(Schema([item]), value)


@pytest.mark.parametrize("item", _ENSURE_LIST_ITEMS, ids=repr)
@pytest.mark.parametrize(
    "value", [1, "x", 2.5, "5", {"a": "x"}, {"a": 1, "c": 2}, (1, 2)], ids=repr
)
def test_ensure_list_item_matches_the_item_schema_on_a_scalar(
    item: Any, value: Any
) -> None:
    """On a lone value, results and errors match Schema(item), the result wrapped."""
    expected = _ensure_list_outcome(Schema(item), value)
    if expected[0] == "ok":
        expected = ("ok", [expected[1]])

    assert _ensure_list_outcome(Schema(EnsureList(item)), value) == expected


@pytest.mark.parametrize(
    "value",
    [[1, 2], 1, None, [], ["x", 1], "x", [[1]], {"a": 1}],
    ids=repr,
)
def test_ensure_list_remove_item_drops_as_its_all_twin(value: Any) -> None:
    """A Remove item drops what it matches, with the results of All(EnsureList(), [item]).

    Errors differ only in the path of a lone value, which has no index.
    """
    item_form = _ensure_list_outcome(Schema(EnsureList(Remove(int))), value)
    all_form = _ensure_list_outcome(Schema(All(EnsureList(), [Remove(int)])), value)

    if not isinstance(value, list) and all_form[0] == "err":
        all_form = ("err", [(msg, path[:-1]) for msg, path in all_form[1]])
    assert item_form == all_form


def test_ensure_list_remove_item_keeps_the_list_schema_marker_semantics() -> None:
    """On a list, a Remove item validates like Schema([Remove(item)])."""
    for value in ([1, 2], [], ["x"], [1, "x"]):
        assert _ensure_list_outcome(
            Schema(EnsureList(Remove(int))), value
        ) == _ensure_list_outcome(Schema([Remove(int)]), value)


def test_ensure_list_remove_item_keeps_the_default_policy() -> None:
    """A mapping inside a Remove item stays strict, as in a list schema."""
    schema = Schema({"k": EnsureList(Remove({"a": int}))}, extra=ALLOW_EXTRA)

    assert schema({"k": {"a": 1}}) == {"k": []}
    assert schema({"k": [{"a": 1}]}) == {"k": []}
    for data in ({"k": {"a": 1, "b": 2}}, {"k": [{"a": 1, "b": 2}]}):
        with pytest.raises(MultipleInvalid):
            schema(data)
    assert EnsureList(Remove({"a": int})).__probatio_needs_extra__() is False


def test_ensure_list_item_hands_the_extra_policy_on() -> None:
    """A mapping item is as open as the mapping around it, as with Maybe."""
    allowing = Schema({"a": EnsureList({"b": int})}, extra=ALLOW_EXTRA)
    removing = Schema({"a": EnsureList({"b": int})}, extra=REMOVE_EXTRA)
    validator = EnsureList({"b": int})

    assert allowing({"a": {"b": 1, "c": 2}}) == {"a": [{"b": 1, "c": 2}]}
    assert removing({"a": [{"b": 1, "c": 2}]}) == {"a": [{"b": 1}]}
    # The shared instance keeps the strict default.
    Schema({"a": validator}, extra=ALLOW_EXTRA)
    with pytest.raises(MultipleInvalid):
        Schema(validator)({"b": 1, "c": 2})


def test_ensure_list_item_rebinds_only_over_a_mapping() -> None:
    """Only an item schema that holds a mapping needs the enclosing extra policy."""
    assert EnsureList({"b": int}).__probatio_needs_extra__() is True
    assert EnsureList(int).__probatio_needs_extra__() is False
    assert EnsureList().__probatio_needs_extra__() is False


def test_ensure_list_item_resolves_self_to_the_item_schema() -> None:
    """A Self inside the item schema refers to the item, in both forms, as in Maybe."""
    schema = Schema(EnsureList({"name": str, Optional("child"): [SelfMarker]}))
    leaf = {"name": "b"}
    tree = {"name": "a", "child": [leaf]}

    assert schema(tree) == [tree]
    assert schema([tree, leaf]) == [tree, leaf]
    with pytest.raises(MultipleInvalid) as excinfo:
        schema([leaf, {"name": "a", "child": [{"name": 1}]}])
    assert [error.path for error in excinfo.value.errors] == [[1, "child", 0, "name"]]


@pytest.mark.eager_interpreted(
    reason="a lazy schema reports a definition error on first use"
)
def test_ensure_list_item_rejects_a_bare_self() -> None:
    """A bare Self as the item has no schema to refer to, as with Maybe."""
    with pytest.raises(SchemaError):
        EnsureList(SelfMarker)


def test_ensure_list_item_reprs_as_a_constructor_call() -> None:
    """EnsureList(item) reprs as a call holding the item schema's repr."""
    assert repr(EnsureList(int)) == "EnsureList(<class 'int'>)"
    assert repr(EnsureList({"a": int})) == "EnsureList({'a': <class 'int'>})"


def test_ensure_list_item_is_compiled_once() -> None:
    """The item schema compiles at construction, not on every call."""
    validator = EnsureList(int)
    compiled = validator._item_schema

    validator([1])
    validator(2)

    assert validator._item_schema is compiled


@pytest.mark.parametrize(
    ("validator", "container"),
    [
        (Sort, list),
        (Dedupe, list),
        (Without, list),
        (Set, set),
        # First and Last pick one item out, so the item type is the return type.
        (First, None),
        (Last, None),
    ],
    ids=lambda argument: getattr(argument, "__name__", argument),
)
def test_a_collection_shaper_keeps_the_element_type(
    validator: type, container: type | None
) -> None:
    """A shaper overloads __call__ so the items it hands back keep their type."""
    # The first overload is the typed one; the second is the catch-all that keeps
    # the validator callable with anything, as the safe contract promises.
    typed_case, catch_all = get_overloads(validator.__call__)

    (type_param,) = typed_case.__type_params__
    hints = get_type_hints(
        typed_case,
        localns={"Iterable": Iterable, type_param.__name__: type_param},
    )
    assert _mentions(hints["value"], type_param)

    if container is None:
        assert hints["return"] is type_param
    else:
        assert get_origin(hints["return"]) is container
        assert get_args(hints["return"]) == (type_param,)

    assert not catch_all.__type_params__


def test_sorted_accepts_ordered_and_rejects_unordered() -> None:
    """Sorted accepts an ascending sequence and rejects an unordered one."""
    assert Schema(Sorted())([1, 2, 3]) == [1, 2, 3]

    with pytest.raises(MultipleInvalid) as caught:
        Schema(Sorted())([3, 1, 2])
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_sorted_rejects_an_unsortable_value() -> None:
    """A non-iterable or incomparable value raises ValueInvalid, not a TypeError."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Sorted())(5)
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_split_divides_a_string() -> None:
    """Split cuts a delimited string, stripping pieces and dropping empties by default."""
    assert Schema(Split(","))("a, b ,c") == ["a", "b", "c"]
    assert Schema(Split(",", drop_empty=False))("a,,c") == ["a", "", "c"]
    assert Schema(Split(",", strip=False))(" a , b ") == [" a ", " b "]


def test_split_rejects_a_non_string() -> None:
    """A non-string cannot be split, so it is rejected."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Split())(5)
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_join_builds_a_string() -> None:
    """Join renders each element and joins them with the separator."""
    assert Schema(Join(","))([1, 2, 3]) == "1,2,3"
    assert Schema(Join("-"))(["a", "b"]) == "a-b"


def test_split_and_join_reject_a_bad_separator_at_build_time() -> None:
    """A non-string (or, for Split, empty) separator is a schema error, raised early.

    Split and Join are called directly (safe validators), so a bad separator would
    otherwise leak a raw ValueError/TypeError from str.split/str.join at call time.
    """
    with pytest.raises(SchemaError):
        Split("")
    with pytest.raises(SchemaError):
        Split(5)  # type: ignore[arg-type]
    with pytest.raises(SchemaError):
        Join(5)  # type: ignore[arg-type]


def test_sort_orders_the_sequence() -> None:
    """Sort returns a new ordered list, ascending by default and descending on request."""
    assert Schema(Sort())([3, 1, 2]) == [1, 2, 3]
    assert Schema(Sort(reverse=True))([1, 3, 2]) == [3, 2, 1]


def test_sort_rejects_incomparable_items() -> None:
    """Items that cannot be ordered are reported cleanly, not leaked as a TypeError."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Sort())([1, "a"])
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_dedupe_drops_repeats_keeping_order() -> None:
    """Dedupe removes duplicates, keeping the first-seen order."""
    assert Schema(Dedupe())([1, 2, 1, 3, 2]) == [1, 2, 3]


def test_dedupe_rejects_an_unhashable_item() -> None:
    """An unhashable item cannot be deduplicated, so it is reported cleanly."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Dedupe())([[1], [1]])
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_first_and_last_pick_an_element() -> None:
    """First returns value[0] and Last returns value[-1]."""
    assert Schema(First())([1, 2, 3]) == 1
    assert Schema(Last())([1, 2, 3]) == 3


def test_first_rejects_an_empty_sequence() -> None:
    """An empty sequence has no first item, so it is rejected."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(First())([])
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_without_drops_the_listed_values() -> None:
    """Without removes every element equal to one of the given values."""
    assert Schema(Without(None, 0))([1, None, 0, 2]) == [1, 2]
    assert Schema(Without(None))([1, None, 2]) == [1, 2]


def test_without_contains_a_hostile_comparison() -> None:
    """An item whose equality raises (a signaling Decimal) is reported cleanly."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Without(0))([Decimal("sNaN")])
    assert isinstance(caught.value.errors[0], ValueInvalid)


@pytest.mark.parametrize(
    "shaper", [Join(), Sort(), Dedupe(), First(), Last(), Without(0)]
)
def test_collection_shapers_reject_a_non_sequence(shaper: object) -> None:
    """A value that is not a list or tuple is rejected rather than mishandled."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(shaper)("not a sequence")
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_collection_shaper_reprs() -> None:
    """Each collection shaper renders as a constructor call for introspection."""
    assert repr(Split(";")) == "Split(sep=';', strip=True, drop_empty=True)"
    assert repr(Join("-")) == "Join('-')"
    assert repr(Sort(reverse=True)) == "Sort(reverse=True)"
    assert repr(Dedupe()) == "Dedupe()"
    assert repr(First()) == "First()"
    assert repr(Last()) == "Last()"
    assert repr(Without(None, 0)) == "Without(None, 0)"
