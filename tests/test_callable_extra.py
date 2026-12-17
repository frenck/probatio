"""Tests for a callable ``extra=`` policy, which decides per unknown key.

The core proof is the equivalence grid: a callable that always answers one
constant behaves exactly like that constant, on every schema shape the policy
reaches and under every way a schema can run. The rest pins what only a
callable can do: answer differently per key, raise its own error, and refuse a
return value that names no policy.
"""

from __future__ import annotations

import collections.abc
import copy
import dataclasses
import functools
import pickle
import typing
from typing import TYPE_CHECKING, Annotated, TypedDict
from typing import Any as TypingAny

import pytest
import voluptuous

from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    All,
    Any,
    BuildPolicy,
    DataclassSchema,
    EnsureList,
    Exclusive,
    Invalid,
    Key,
    Maybe,
    MultipleInvalid,
    Optional,
    Remove,
    Required,
    Schema,
    TypedDictSchema,
    get_build_policy,
    set_build_policy,
)
from probatio._engine import _MappingValidator
from probatio.error import SchemaError
from probatio.model import SchemaMixin

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def esphome_extra(key: TypingAny) -> int:
    """Drop the ``id`` key ESPHome stamps on a config, reject any other unknown key."""
    return REMOVE_EXTRA if key == "id" else PREVENT_EXTRA


def vendor_extra(key: TypingAny) -> int:
    """Keep ``x-`` vendor keys, drop ``_`` private keys, reject the rest."""
    if isinstance(key, str) and key.startswith("x-"):
        return ALLOW_EXTRA
    if isinstance(key, str) and key.startswith("_"):
        return REMOVE_EXTRA
    return PREVENT_EXTRA


class _Counter:
    """A callable policy that answers one constant and records every key it saw."""

    def __init__(self, answer: int) -> None:
        """Answer ``answer`` for every key."""
        self.answer = answer
        self.keys: list[TypingAny] = []

    def __call__(self, key: TypingAny) -> int:
        """Record ``key`` and answer the fixed policy."""
        self.keys.append(key)
        return self.answer


def _outcome(schema: Schema, data: TypingAny) -> TypingAny:
    """Run ``schema``, returning the result or every error's class, text and path."""
    try:
        return ("ok", schema(data))
    except MultipleInvalid as exc:
        return (
            "error",
            [
                (
                    type(error).__name__,
                    str(error),
                    error.path,
                    getattr(error, "candidates", None),
                )
                for error in exc.errors
            ],
        )


# Each schema the policy reaches, built around an ``extra`` argument, with the
# inputs it is probed with: none unknown, one, several, and an unknown key beside
# an invalid known value.
_GRID: dict[str, tuple[Callable[[TypingAny], Schema], list[TypingAny]]] = {
    "flat": (
        lambda extra: Schema(
            {Required("name"): str, Optional("port", default=80): int}, extra=extra
        ),
        [
            {"name": "app"},
            {"name": "app", "nmae": 1},
            {"name": "app", "x": 1, "y": 2, "port": 1},
            {"name": 5, "debug": True},
        ],
    ),
    "nested dict": (
        lambda extra: Schema({"name": str, "inner": {"a": int}}, extra=extra),
        [
            {"name": "app", "inner": {"a": 1}},
            {"name": "app", "inner": {"a": 1, "b": 2}},
            {"name": "app", "c": 1, "inner": {"a": "x", "b": 2}},
        ],
    ),
    "dict in list": (
        lambda extra: Schema({"items": [{"a": int}]}, extra=extra),
        [
            {"items": [{"a": 1}]},
            {"items": [{"a": 1, "b": 2}, {"a": "x", "c": 3}]},
        ],
    ),
    "Maybe": (
        lambda extra: Schema({"opt": Maybe({"a": int})}, extra=extra),
        [{"opt": None}, {"opt": {"a": 1, "b": 2}}, {"opt": {"a": "x", "b": 2}}],
    ),
    "Any branches": (
        lambda extra: Schema({"v": Any({"a": int}, {"b": str})}, extra=extra),
        [{"v": {"a": 1}}, {"v": {"a": 1, "z": 2}}, {"v": {"z": 2}}],
    ),
    "All branches": (
        lambda extra: Schema({"v": All({"a": int}, dict)}, extra=extra),
        [{"v": {"a": 1}}, {"v": {"a": 1, "z": 2}}, {"v": {"a": "x", "z": 2}}],
    ),
    "nested Schema with its own extra": (
        lambda extra: Schema(
            {
                "allow": Schema({"a": int}, extra=ALLOW_EXTRA),
                "strict": Schema({"a": int}),
            },
            extra=extra,
        ),
        [
            {"allow": {"a": 1, "b": 2}, "strict": {"a": 1}},
            {"allow": {"a": 1}, "strict": {"a": 1, "b": 2}, "c": 3},
        ],
    ),
    "markers": (
        lambda extra: Schema(
            {
                Required("a"): int,
                Optional("b"): int,
                Remove("c"): int,
                Exclusive("x", "g"): int,
                Exclusive("y", "g"): int,
            },
            extra=extra,
        ),
        [
            {"a": 1, "c": 2},
            {"a": 1, "c": "not an int", "d": 4},
            {"a": 1, "x": 1, "y": 2, "z": 3},
            {"b": "x", "e": 5},
        ],
    ),
    "type key": (
        lambda extra: Schema({str: int}, extra=extra),
        [{"a": 1}, {"a": 1, 2: 3}, {"a": "x", 2: 3}],
    ),
    "named and type keys": (
        lambda extra: Schema({"name": str, int: str}, extra=extra),
        [{"name": "a", 1: "b"}, {"name": "a", 1: 2, "z": 3, 2.5: 1}],
    ),
}

_CASES = [
    pytest.param(build, data, id=f"{name}-{index}")
    for name, (build, inputs) in _GRID.items()
    for index, data in enumerate(inputs)
]

_POLICIES = {
    "PREVENT_EXTRA": PREVENT_EXTRA,
    "ALLOW_EXTRA": ALLOW_EXTRA,
    "REMOVE_EXTRA": REMOVE_EXTRA,
}


@pytest.fixture(params=["interpreted", "compiled", "lazy"])
def mode(request: pytest.FixtureRequest) -> Iterator[str]:
    """Run a test with schemas interpreted, compiled, or built lazily."""
    if request.param != "lazy":
        yield request.param
        return

    original = get_build_policy()
    set_build_policy(BuildPolicy.LAZY)
    try:
        yield request.param
    finally:
        set_build_policy(original)


@pytest.mark.parametrize("policy", _POLICIES.values(), ids=_POLICIES)
@pytest.mark.parametrize(("build", "data"), _CASES)
def test_a_constant_callable_behaves_like_the_constant(
    build: Callable[[TypingAny], Schema], data: TypingAny, policy: int, mode: str
) -> None:
    """A callable always answering one constant gives that constant's result and errors."""
    constant = build(policy)
    decided = build(lambda _key: policy)
    if mode == "compiled":
        constant.compile()
        decided.compile()

    # Twice, so a schema that compiles on use is measured both before and after.
    for _ in range(2):
        assert _outcome(decided, copy.deepcopy(data)) == _outcome(
            constant, copy.deepcopy(data)
        )


def test_esphome_drops_id_and_rejects_the_rest() -> None:
    """The ESPHome policy drops ``id`` and rejects other unknown keys with a suggestion."""
    schema = Schema({"name": str, "port": int}, extra=esphome_extra)

    assert schema({"name": "app", "id": "node"}) == {"name": "app"}

    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": "app", "id": "node", "prot": 80})
    (error,) = caught.value.errors
    assert error.path == ["prot"]
    assert str(error) == "not a valid option, did you mean 'port'? at 'prot'"


def test_a_callable_keeps_drops_and_rejects_per_key() -> None:
    """One payload can have a key kept, one dropped and one rejected."""
    schema = Schema({"name": str}, extra=vendor_extra)

    assert schema({"name": "a", "x-trace": 1, "_cache": 2}) == {
        "name": "a",
        "x-trace": 1,
    }
    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": "a", "x-trace": 1, "_cache": 2, "other": 3})
    assert [error.path for error in caught.value.errors] == [["other"]]


def test_the_callable_reaches_nested_mappings() -> None:
    """Mappings in values, lists and Maybe are asked with their own unknown keys."""
    schema = Schema(
        {"a": {"b": int}, "l": [{"c": int}], "m": Maybe({"d": int})},
        extra=vendor_extra,
    )

    result = schema(
        {
            "a": {"b": 1, "x-a": 1, "_a": 1},
            "l": [{"c": 1, "x-l": 1, "_l": 1}],
            "m": {"d": 1, "x-m": 1, "_m": 1},
        }
    )
    assert result == {
        "a": {"b": 1, "x-a": 1},
        "l": [{"c": 1, "x-l": 1}],
        "m": {"d": 1, "x-m": 1},
    }

    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": {"b": 1, "q": 1}, "l": [{"c": 1, "r": 1}], "m": {"d": 1, "s": 1}})
    assert sorted(error.path for error in caught.value.errors) == [
        ["a", "q"],
        ["l", 0, "r"],
        ["m", "s"],
    ]


def test_a_nested_schema_with_its_own_extra_never_asks_the_callable() -> None:
    """A nested Schema keeps its own policy, so its unknown keys skip the callable."""
    counter = _Counter(ALLOW_EXTRA)
    schema = Schema({"inner": Schema({"a": int}, extra=REMOVE_EXTRA)}, extra=counter)

    assert schema({"inner": {"a": 1, "b": 2}, "c": 3}) == {"inner": {"a": 1}, "c": 3}
    assert counter.keys == ["c"]


def test_an_invalid_from_the_callable_is_reported_at_the_key() -> None:
    """An Invalid the callable raises is collected at the key's path, beside other errors."""

    def deprecated(key: TypingAny) -> int:
        """Reject a known old key with its own message."""
        if key == "host":
            message = "'host' was renamed to 'address'"
            raise Invalid(message)
        return PREVENT_EXTRA

    schema = Schema({"address": str, "port": int}, extra=deprecated)

    with pytest.raises(MultipleInvalid) as caught:
        schema({"host": "h", "port": "x"})
    rendered = sorted((error.path, error.msg) for error in caught.value.errors)
    assert rendered == [
        (["host"], "'host' was renamed to 'address'"),
        (["port"], "expected int"),
    ]


def test_a_multiple_invalid_from_the_callable_is_reported_leaf_by_leaf() -> None:
    """A MultipleInvalid the callable raises contributes each of its errors at the key."""

    def twice(_key: TypingAny) -> int:
        """Reject a key with two errors at once."""
        raise MultipleInvalid([Invalid("first"), Invalid("second")])

    with pytest.raises(MultipleInvalid) as caught:
        Schema({"a": int}, extra=twice)({"a": 1, "b": 2})
    assert [(error.path, error.msg) for error in caught.value.errors] == [
        (["b"], "first"),
        (["b"], "second"),
    ]


@pytest.mark.parametrize(
    "answer", [None, "1", 1.0, 3, -1], ids=["None", "'1'", "1.0", "3", "-1"]
)
def test_a_return_that_names_no_policy_is_a_schema_error(answer: TypingAny) -> None:
    """A callable answering anything but a policy raises SchemaError naming key and value."""
    schema = Schema({"a": int}, extra=lambda _key: answer)

    with pytest.raises(SchemaError) as caught:
        schema({"a": 1, "unknown": 2})
    assert "'unknown'" in str(caught.value)
    assert repr(answer) in str(caught.value)


def test_a_bad_return_names_a_key_whose_repr_raises_by_its_type() -> None:
    """A key whose ``__repr__`` raises still gets the SchemaError, naming the key's type."""

    class Unprintable:
        """A hashable key whose ``repr`` raises."""

        def __repr__(self) -> str:
            raise RuntimeError

    schema = Schema({"a": int}, extra=lambda _key: None)

    with pytest.raises(SchemaError, match="for key <Unprintable>"):
        schema({"a": 1, Unprintable(): 2})


def test_a_bad_return_is_not_swallowed_by_a_combinator() -> None:
    """The SchemaError is a bug report, so an Any branch does not treat it as a miss."""
    schema = Schema(Any({"a": int}, {"b": int}), extra=lambda _key: None)

    with pytest.raises(SchemaError):
        schema({"a": 1, "z": 2})


def test_true_and_false_answer_like_the_constants_they_equal() -> None:
    """``True`` keeps a key like ALLOW_EXTRA, ``False`` rejects it like PREVENT_EXTRA."""
    schema = Schema({"a": int}, extra=lambda key: key.startswith("x-"))

    assert schema({"a": 1, "x-b": 2}) == {"a": 1, "x-b": 2}
    with pytest.raises(MultipleInvalid):
        schema({"a": 1, "b": 2})


def test_matched_keys_never_reach_the_callable() -> None:
    """Only keys no schema key took are asked about; a covered payload asks nothing."""
    counter = _Counter(PREVENT_EXTRA)
    schema = Schema(
        {Required("a"): int, Optional("b"): {"c": int}, str: str}, extra=counter
    )

    schema({"a": 1, "b": {"c": 2}, "name": "x"})
    assert counter.keys == []

    with pytest.raises(MultipleInvalid):
        schema({"a": 1, "b": {"c": 2, "d": 3}, 5: "x"})
    assert counter.keys == ["d", 5]


def test_a_remove_key_whose_value_fails_reaches_the_callable() -> None:
    """A Remove key with an invalid value is unmatched, so the policy decides it."""
    counter = _Counter(ALLOW_EXTRA)
    schema = Schema({Remove("a"): int}, extra=counter)

    assert schema({"a": 1}) == {}
    assert schema({"a": "x"}) == {"a": "x"}
    assert counter.keys == ["a"]


def test_a_callable_policy_is_never_compiled() -> None:
    """Code generation declines a callable policy, which stays on the interpreted engine."""
    decided = Schema({"a": int}, extra=esphome_extra, compile=True)
    decided.compile()
    constant = Schema({"a": int}, extra=REMOVE_EXTRA, compile=True)
    constant.compile()

    assert isinstance(decided._compiled, _MappingValidator)
    assert not isinstance(constant._compiled, _MappingValidator)
    assert decided({"a": 1, "id": 2}) == {"a": 1}


def test_extra_holds_the_callable() -> None:
    """``schema.extra`` is the callable itself."""
    assert Schema({"a": int}, extra=esphome_extra).extra is esphome_extra


def test_extend_keeps_the_callable_unless_it_passes_its_own() -> None:
    """``extend`` inherits a callable policy, and an ``extra`` it is given replaces it."""
    schema = Schema({"a": int}, extra=esphome_extra)

    kept = schema.extend({"b": int})
    assert kept.extra is esphome_extra
    assert kept({"a": 1, "b": 2, "id": 3}) == {"a": 1, "b": 2}

    replaced = schema.extend({"b": int}, extra=vendor_extra)
    assert replaced.extra is vendor_extra
    assert kept.extend({}, extra=ALLOW_EXTRA).extra == ALLOW_EXTRA


def test_extend_with_a_schema_compares_the_callable_by_identity() -> None:
    """An extension Schema merges under the same callable and is refused under another."""
    schema = Schema({"a": int}, extra=esphome_extra)

    merged = schema.extend(Schema({"b": int}, extra=esphome_extra))
    assert merged({"a": 1, "b": 2, "id": 3}) == {"a": 1, "b": 2}

    with pytest.raises(SchemaError):
        schema.extend(Schema({"b": int}, extra=vendor_extra))


@pytest.mark.parametrize(
    ("policy", "shown"),
    [
        (esphome_extra, "extra=esphome_extra,"),
        (_Counter.__call__, "extra=_Counter.__call__,"),
        (lambda _key: 0, "extra=<lambda>,"),
        (
            functools.partial(max, 0),
            "extra=functools.partial(<built-in function max>, 0),",
        ),
    ],
    ids=["function", "method", "lambda", "partial"],
)
def test_repr_names_the_callable(policy: TypingAny, shown: str) -> None:
    """repr shows a callable policy by its qualified name, or its repr without one."""
    assert shown in repr(Schema({"a": int}, extra=policy))


def test_a_schema_with_a_module_level_callable_pickles() -> None:
    """Pickling keeps the callable by reference, and the copy decides the same way."""
    schema = Schema({"a": int}, extra=esphome_extra)

    restored = pickle.loads(pickle.dumps(schema))  # noqa: S301 - our own bytes

    assert restored.extra is esphome_extra
    assert restored({"a": 1, "id": 2}) == {"a": 1}


@pytest.mark.parametrize("copier", [copy.copy, copy.deepcopy], ids=["copy", "deepcopy"])
def test_a_schema_with_a_callable_copies(copier: Callable[[Schema], Schema]) -> None:
    """A copied schema keeps the callable and decides the same way."""
    copied = copier(Schema({"a": int}, extra=esphome_extra))

    assert copied.extra is esphome_extra
    assert copied({"a": 1, "id": 2}) == {"a": 1}


def test_a_class_is_still_read_through_int() -> None:
    """A class is callable, but ``extra=int`` still raises voluptuous's TypeError."""
    with pytest.raises(TypeError):
        Schema({"a": int}, extra=int)
    with pytest.raises(TypeError):
        voluptuous.Schema({"a": int}, extra=int)


def test_voluptuous_refuses_a_callable_at_construction() -> None:
    """voluptuous raises TypeError for a callable, so no working voluptuous code changes."""
    with pytest.raises(TypeError):
        voluptuous.Schema({"a": int}, extra=esphome_extra)


@dataclasses.dataclass
class _Device:
    """A dataclass built under a callable policy."""

    name: str


def test_a_dataclass_schema_takes_a_callable() -> None:
    """A dataclass drops what the callable removes and builds from what it keeps."""
    schema = DataclassSchema(_Device, extra=vendor_extra)

    assert schema({"name": "a", "x-trace": 1, "_cache": 2}) == _Device(name="a")
    with pytest.raises(MultipleInvalid):
        schema({"name": "a", "other": 1})


@dataclasses.dataclass
class _Mixed(SchemaMixin, extra=esphome_extra):
    """A SchemaMixin dataclass whose class argument is a callable policy."""

    name: str


def test_schema_mixin_takes_a_callable() -> None:
    """``SchemaMixin`` records a callable policy and validates under it."""
    assert _Mixed.from_dict({"name": "a", "id": 1}) == _Mixed(name="a")
    with pytest.raises(MultipleInvalid):
        _Mixed.from_dict({"name": "a", "other": 1})


@dataclasses.dataclass
class _Inner:
    """The nested dataclass a ``Key(extra=...)`` field pins a policy on."""

    value: int


@dataclasses.dataclass
class _Outer:
    """A dataclass whose nested field carries its own callable policy."""

    inner: Annotated[_Inner, Key(extra=esphome_extra)]


def test_a_key_pins_a_callable_on_a_nested_field() -> None:
    """``Key(extra=callable)`` applies the callable to that field's subtree only."""
    schema = DataclassSchema(_Outer)

    assert schema({"inner": {"value": 1, "id": 2}}) == _Outer(inner=_Inner(value=1))
    with pytest.raises(MultipleInvalid):
        schema({"inner": {"value": 1}, "id": 2})


class _Payload(TypedDict):
    """A TypedDict validated under a callable policy."""

    name: str


def test_a_typeddict_schema_takes_a_callable() -> None:
    """A TypedDict keeps, drops and rejects unknown keys as the callable says."""
    schema = TypedDictSchema(_Payload, extra=vendor_extra)

    assert schema({"name": "a", "x-trace": 1, "_cache": 2}) == {
        "name": "a",
        "x-trace": 1,
    }
    with pytest.raises(MultipleInvalid):
        schema({"name": "a", "other": 1})


class _UnhashablePolicy:
    """A callable policy that, like any class defining ``__eq__`` alone, is unhashable."""

    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        """Equal to any other instance."""
        return isinstance(other, _UnhashablePolicy)

    def __call__(self, key: TypingAny) -> int:
        """Drop ``id``, reject the rest."""
        return esphome_extra(key)


@dataclasses.dataclass
class _Tree:
    """A recursive dataclass, so the builder keys its schema by policy."""

    name: str
    children: list[_Tree] = dataclasses.field(default_factory=list)


class _TreeDict(TypedDict):
    """A recursive TypedDict, so the builder keys its schema by policy."""

    name: str
    children: list[_TreeDict]


def test_dataclass_and_typeddict_take_an_unhashable_callable() -> None:
    """A callable that cannot be hashed still builds and recurses under its policy."""
    tree = DataclassSchema(_Tree, extra=_UnhashablePolicy())
    typed = TypedDictSchema(_TreeDict, extra=_UnhashablePolicy())
    data = {"name": "a", "id": 1, "children": [{"name": "b", "id": 2, "children": []}]}

    assert tree(data) == _Tree(name="a", children=[_Tree(name="b")])
    assert typed(data) == {"name": "a", "children": [{"name": "b", "children": []}]}
    with pytest.raises(MultipleInvalid):
        tree({"name": "a", "children": [{"name": "b", "other": 1}]})


class _EqualsEverything:
    """A callable policy whose ``==`` claims to equal any constant."""

    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        """Claim equality with anything."""
        return True

    def __call__(self, _key: TypingAny) -> int:
        """Drop every unknown key."""
        return REMOVE_EXTRA


class _CallableInt(int):
    """An int that is also callable: being callable is what makes it a policy."""

    def __call__(self, _key: TypingAny) -> int:
        """Drop every unknown key."""
        return REMOVE_EXTRA


@pytest.mark.parametrize(
    "policy", [_EqualsEverything(), _CallableInt(ALLOW_EXTRA)], ids=["eq", "int"]
)
def test_a_callable_is_asked_whatever_it_compares_equal_to(policy: TypingAny) -> None:
    """A callable policy is never taken for the constant it claims to equal."""
    schema = Schema({"a": {"b": int}}, extra=policy)

    assert schema({"a": {"b": 1, "x": 2}, "y": 3}) == {"a": {"b": 1}}


def test_schema_mixin_hints_resolve() -> None:
    """``get_type_hints`` resolves the callable in ``SchemaMixin``'s ``extra`` hint."""
    hints = typing.get_type_hints(SchemaMixin.__init_subclass__)

    assert hints["extra"] == int | collections.abc.Callable[[TypingAny], int] | None


@pytest.mark.parametrize(
    "wrap",
    [Maybe, EnsureList, lambda inner: Any(inner, None)],
    ids=["Maybe", "EnsureList", "Any"],
)
def test_a_callable_equal_to_prevent_reaches_wrapped_mappings(
    wrap: Callable[[TypingAny], TypingAny],
) -> None:
    """A callable equal to ``PREVENT_EXTRA`` is still rebound into wrapped mappings."""
    schema = Schema({"a": wrap({"b": int})}, extra=_CallableInt(PREVENT_EXTRA))
    removing = Schema({"a": wrap({"b": int})}, extra=REMOVE_EXTRA)
    data = {"a": {"b": 1, "x": 2}}

    assert schema(data) == removing(data)
    assert "x" not in str(schema(data))


def test_extend_tells_a_callable_from_the_constant_it_equals() -> None:
    """``extend`` refuses an extension whose callable merely equals the constant."""
    with pytest.raises(SchemaError, match="extend cannot preserve"):
        Schema({"a": int}, extra=ALLOW_EXTRA).extend(
            Schema({"b": int}, extra=_CallableInt(ALLOW_EXTRA))
        )

    policy = _CallableInt(ALLOW_EXTRA)
    merged = Schema({"a": int}, extra=policy).extend(Schema({"b": int}, extra=policy))
    assert merged({"a": 1, "b": 2, "x": 3}) == {"a": 1, "b": 2}
