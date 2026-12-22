"""Tests for the compiled-variant code generator (the ``compile`` flag).

A compiled schema must be behaviorally identical to its interpreted twin; the
generator's whole safety argument is that any failure bails to the interpreted
validator. These tests pin both the parity and which shapes do (and do not)
generate.
"""

from __future__ import annotations

import gc
import re
import time
import weakref
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field, make_dataclass
from enum import Enum, IntEnum, StrEnum
from math import inf, nan
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Literal, NotRequired, TypedDict
from typing import Any as TypingAny

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    UNDEFINED,
    All,
    Any,
    Byte,
    Coerce,
    CompilePolicy,
    DataclassSchema,
    DictInvalid,
    EnsureList,
    ExactSequence,
    Exclusive,
    Forbidden,
    In,
    Inclusive,
    Invalid,
    Key,
    Latitude,
    Length,
    Longitude,
    Match,
    Maybe,
    Msg,
    MultipleInvalid,
    Negative,
    NonNegative,
    Optional,
    Positive,
    Range,
    Remove,
    Required,
    Schema,
    Self,
    SmallFloat,
    SomeOf,
    TaggedUnion,
    TypedDictSchema,
    Union,
    Unordered,
    create_dataclass_schema,
    from_json_schema,
    from_openapi,
    set_compile_policy,
)
from probatio._codegen import (
    _JUDGED_CLASSES,
    _PLAIN_DICT_SUBCLASS_IDS,
    _emitters,
    _is_plain_dict_subclass,
    compile_mapping,
)
from probatio._engine import _MappingValidator
from probatio.codecs.jsonschema._nodes import (
    _ContainsCount,
    _DeferredRef,
    _JsonNumberType,
    _JsonPrefixItems,
    _Not,
    _WhenType,
)
from probatio.schema import _AUTO_COMPILE_THRESHOLD
from tests import strategies

if TYPE_CHECKING:
    from collections.abc import Callable, ItemsView, Iterator


def _is_compiled(schema: Schema) -> bool:
    """Report whether the schema swapped in a generated validator."""
    return getattr(schema._compiled, "__name__", "") == "_validate"


def _key_order(value: object) -> object:
    """Capture the key order of a result, recursively, as something comparable.

    Two dicts holding the same pairs in a different order compare equal, so an
    order-only divergence between the two paths slips straight through ``==``
    (that is how issue #307 survived the differential tests and the compiled CI
    lane). This makes the layout part of what is compared.
    """
    if isinstance(value, dict):
        return tuple((key, _key_order(item)) for key, item in value.items())
    if isinstance(value, list):
        return [_key_order(item) for item in value]
    return None


def _outcome(schema: Schema, data: object) -> object:
    """Reduce a validation to a comparable result or a structured error."""
    try:
        result = schema(data)
    except MultipleInvalid as err:
        return (
            "err",
            str(err),
            tuple(tuple(e.path) for e in err.errors),
            tuple(e.code for e in err.errors),
        )
    return ("ok", result, type(result).__name__, _key_order(result))


# Schema builders, each exercised interpreted and compiled. Keep them varied:
# types, defaults, a declining default, Coerce/Range/In, nested, and each extra
# policy.
_BUILDERS = {
    "types": lambda **k: Schema(
        {Required("n"): str, "p": int, "ok": bool, "f": float}, **k
    ),
    "defaults": lambda **k: Schema(
        {Required("n"): str, Optional("p", default=8080): int}, **k
    ),
    "factory_default": lambda **k: Schema({Optional("tags", default=list): [str]}, **k),
    "declining_default": lambda **k: Schema(
        {Optional("x", default=lambda: UNDEFINED): int}, **k
    ),
    "coerce_range": lambda **k: Schema(
        {Optional("port", default=80): All(Coerce(int), Range(min=1, max=65535))}, **k
    ),
    "membership": lambda **k: Schema({Optional("mode"): In(["a", "b", "c"])}, **k),
    # Keyed on "x" so the unhashable "x" inputs reach the frozenset membership: an
    # unhashable value must bail to the engine, not crash the generated code.
    "in_value": lambda **k: Schema({"x": In(["a", "b", "c"])}, **k),
    "nested": lambda **k: Schema(
        {Required("srv"): {Required("host"): str, "port": int}}, **k
    ),
    "any_value": lambda **k: Schema({"v": Any(int, str)}, **k),
    "allow_extra": lambda **k: Schema({"a": int}, extra=ALLOW_EXTRA, **k),
    "remove_extra": lambda **k: Schema({"a": int}, extra=REMOVE_EXTRA, **k),
    # Inlining variety: float coerce, a one-sided exclusive range with a bare type
    # in the All chain, non-numeric range bounds (closure), case-folding In
    # (closure), an unhashable In container (list fallback), an Enum (closure), and
    # an All whose second branch is a plain callable (closure).
    "coerce_float": lambda **k: Schema({"x": Coerce(float)}, **k),
    "range_excl": lambda **k: Schema(
        {"x": All(int, Range(min=0, max=10, min_included=False, max_included=False))},
        **k,
    ),
    "range_strings": lambda **k: Schema({"x": Range(min="a", max="z")}, **k),
    "in_fold": lambda **k: Schema({"x": In(["a", "b"], fold_case=True)}, **k),
    "in_unhashable": lambda **k: Schema({"x": In([[1], [2]])}, **k),
    "enum_value": lambda **k: Schema({"x": _Color}, **k),
    "all_callable": lambda **k: Schema({"x": All(int, lambda v: v)}, **k),
    "coerce_str": lambda **k: Schema({"x": Coerce(str)}, **k),
    "range_min_only": lambda **k: Schema({"x": All(int, Range(min=0))}, **k),
    "range_max_only": lambda **k: Schema({"x": All(int, Range(max=100))}, **k),
    # Bounds whose repr is not source: ``inf`` and ``nan`` are not names, and an
    # IntEnum member reprs as ``<_Level.LOW: 1>``. They must compile, not crash.
    "range_neg_inf": lambda **k: Schema({"x": Range(min=float("-inf"))}, **k),
    "range_inf": lambda **k: Schema({"x": Range(max=float("inf"))}, **k),
    "range_nan": lambda **k: Schema({"x": Range(min=nan)}, **k),
    "range_int_enum": lambda **k: Schema(
        {"x": Range(min=_Level.LOW, max=_Level.HIGH)}, **k
    ),
    "range_int_enum_coerced": lambda **k: Schema(
        {"x": All(Coerce(int), Range(min=_Level.LOW))}, **k
    ),
    "length_int_enum": lambda **k: Schema(
        {"x": Length(min=_Level.LOW, max=_Level.HIGH)}, **k
    ),
    # A bound past Python's limit for writing an int out as text: its ``repr``
    # raises, so it cannot be emitted as a constant.
    "range_huge_int": lambda **k: Schema({"x": All(int, Range(max=10**5000))}, **k),
    "length_huge_int": lambda **k: Schema({"x": Length(max=10**5000)}, **k),
    # A bound whose own comparison raises: the interpreted validator reports it as
    # invalid, so the compiled check must bail there rather than leak the TypeError.
    "range_refusing_bound": lambda **k: Schema({"x": Range(min=_RefusingInt(1))}, **k),
    "length_refusing_bound": lambda **k: Schema(
        {"x": Length(max=_RefusingInt(4))}, **k
    ),
    # Any inlining: all-types with None (allow_none), and a mixed Any with a
    # non-type branch that falls back to the closure.
    "any_maybe": lambda **k: Schema({"x": Any(int, None)}, **k),
    "any_mixed": lambda **k: Schema({"x": Any(int, In(["a", "b"]))}, **k),
    # Maybe(X): one inlinable branch plus None inlines as a None guard around X; a
    # non-inlinable inner branch falls back to the closure. A two-non-None mixed Any
    # is left to the closure on purpose (a cascade could defer-then-mismatch).
    "maybe_validated": lambda **k: Schema(
        {"x": Any(All(Coerce(int), Range(min=0)), None)}, **k
    ),
    "maybe_noninline": lambda **k: Schema(
        {"x": Any(In(["a", "b"], fold_case=True), None)}, **k
    ),
    "any_unsound": lambda **k: Schema({"x": Any(Coerce(int), float)}, **k),
    # An all-literal Any is a membership test, inlined like In; a literal Any with
    # None mixed in still inlines (None is a member); a mixed type/literal does not.
    "any_literals": lambda **k: Schema({"x": Any("a", "b", "c")}, **k),
    "any_literals_none": lambda **k: Schema({"x": Any("on", "off", None)}, **k),
    # Sequence inlining: a single inlinable element (compiled to a loop), a
    # transforming element (Coerce per item), a multi-element list (an each-item
    # union, left to the closure), and a non-inlinable element (also a closure).
    "list_type": lambda **k: Schema({"x": [str]}, **k),
    "list_coerce": lambda **k: Schema({"x": [All(Coerce(int), Range(min=0))]}, **k),
    "list_multi": lambda **k: Schema({"x": [str, int]}, **k),
    "list_closure": lambda **k: Schema({"x": [In(["a", "b"], fold_case=True)]}, **k),
    # A nested mapping value, compiled recursively (the inner mapping generates too).
    "nested_map": lambda **k: Schema(
        {Required("srv"): {Required("host"): str, "port": int}}, **k
    ),
    # Length inlining: an integer-bounded len check (both bounds, then each single
    # bound), a no-bounds Length (always passes, so it emits nothing), and a
    # non-integer bound (unusual for a length, left to the closure). Match inlining:
    # an anchored regex, hit and miss and a non-string that bails on the TypeError.
    "length": lambda **k: Schema({"x": All(str, Length(min=2, max=4))}, **k),
    "length_min_only": lambda **k: Schema({"x": All(str, Length(min=2))}, **k),
    "length_max_only": lambda **k: Schema({"x": All(str, Length(max=4))}, **k),
    "length_no_bounds": lambda **k: Schema({"x": All(str, Length())}, **k),
    "length_float_bound": lambda **k: Schema({"x": Length(min=1.5)}, **k),
    "match": lambda **k: Schema({"x": Match(r"^[a-z]+$")}, **k),
    # EnsureList is not inlined: the generated code calls it as an opaque
    # validator, with or without an item schema, and has to agree on every path.
    "ensure_list": lambda **k: Schema({"x": EnsureList()}, **k),
    "ensure_list_item": lambda **k: Schema({"x": EnsureList(Coerce(int))}, **k),
    "ensure_list_mapping": lambda **k: Schema(
        {"x": EnsureList({"a": int})}, extra=ALLOW_EXTRA, **k
    ),
}


class _Color(Enum):
    RED = "red"
    BLUE = "blue"


class _Level(IntEnum):
    """An integer enum: its members are int instances, but repr is not source."""

    LOW = 1
    HIGH = 4


class _RefusingInt(int):
    """An int whose comparisons raise, so a check against it can only fail."""

    def __lt__(self, other: int) -> bool:
        """Refuse every ordering comparison."""
        msg = "no ordering"
        raise TypeError(msg)

    __le__ = __gt__ = __ge__ = __lt__


class _Svc(StrEnum):
    """A string enum: its members are str instances, but repr is not source."""

    ON = "on"
    OFF = "off"


_INPUTS: list[object] = [
    {"n": "x", "p": 1, "ok": True, "f": 1.5},
    {"n": "x"},
    {},
    {"p": "443"},
    {"port": "80"},
    {"port": 99999},
    {"mode": "a"},
    {"mode": "z"},
    {"srv": {"host": "h", "port": 2}},
    {"srv": {"host": 5}},
    {"srv": "no"},
    {"a": 1, "b": 2},
    {"a": "no"},
    {"x": 3},
    {"v": 1},
    {"v": [1]},
    {"n": 1},
    {"tags": ["a", "b"]},
    {"tags": [1]},
    {"unexpected": 1},
    # Exercise the inlined value paths (float coerce, exclusive/string range,
    # case-folding and unhashable In, Enum, callable All).
    {"x": 1.5},
    {"x": 5},
    {"x": "5"},
    {"x": [1]},
    {"x": [9]},
    {"x": ["a", "b"]},
    {"x": ["5", "10"]},
    {"x": ["A"]},
    {"x": [1, "a"]},
    {"x": "a"},
    {"x": "off"},
    {"x": "m"},
    {"x": "A"},
    {"x": "red"},
    {"x": 0},
    {"x": []},
    {"x": -1},
    {"x": 200},
    {"x": "hi"},
    {"x": None},
    # Length/Match: an in-range lowercase hit, an over-length value that still
    # matches the regex, a zero-length string, and (reusing the cases above) a
    # too-short "a", an uppercase miss "A", and a non-string 5 that bails on
    # len/match.
    {"x": "abc"},
    {"x": "abcdef"},
    {"x": ""},
    # A mapping alone and in a list, for an item schema over a mapping.
    {"x": {"a": 1, "b": 2}},
    {"x": [{"a": "no"}, {"a": 1}, {"a": "x"}]},
    # Inputs whose key order is not the schema's declaration order: the result must
    # be laid out the way the input is, not the way the schema is written (issue
    # #307). Reversed against "types", against "defaults" (leaving the defaulted key
    # to be appended), an extra key ahead of a known one, and a reversed nested value.
    {"f": 1.5, "ok": True, "p": 1, "n": "x"},
    {"p": 1, "n": "x"},
    {"b": 2, "a": 1},
    {"srv": {"port": 2, "host": "h"}},
]


@pytest.mark.parametrize("name", list(_BUILDERS))
def test_compiled_matches_interpreted(name: str) -> None:
    """A compiled schema returns and raises exactly what the interpreted one does."""
    interpreted = _BUILDERS[name](compile=False)
    compiled = _BUILDERS[name](compile=True)

    for data in _INPUTS:
        assert _outcome(interpreted, dict(data)) == _outcome(  # type: ignore[arg-type]
            compiled,
            dict(data),  # type: ignore[arg-type]
        )

    # The first call above resolved the lazy bootstrap; confirm it actually compiled.
    assert _is_compiled(compiled)


def test_same_shape_schemas_stay_isolated_through_the_code_cache() -> None:
    """Same-shape schemas reuse the cached code object but keep their own validators.

    ``{"x": int}`` and ``{"x": str}`` generate byte-identical source, so they share
    one cached code object; the difference lives in each schema's namespace. Each must
    still enforce its own type.
    """
    a = Schema({"x": int}, compile=True).compile()
    b = Schema({"x": str}, compile=True).compile()

    assert _is_compiled(a)
    assert _is_compiled(b)
    assert a({"x": 1}) == {"x": 1}
    assert b({"x": "hi"}) == {"x": "hi"}
    assert _outcome(a, {"x": "no"})[0] == "err"
    assert _outcome(b, {"x": 5})[0] == "err"


def test_dict_subclass_is_preserved_when_compiled() -> None:
    """The compiled fast path preserves a dict subclass, like the engine."""

    class Node(dict):
        pass

    compiled = Schema({"a": int}, compile=True)
    result = compiled(Node({"a": 1}))
    assert result == {"a": 1}
    assert type(result) is Node


def test_foreign_mapping_falls_back_to_interpreted() -> None:
    """A non-dict Mapping takes the interpreted path and still validates."""
    compiled = Schema({"a": int}, compile=True)
    assert compiled(MappingProxyType({"a": 1})) == {"a": 1}


def test_required_missing_bails_to_the_real_error() -> None:
    """A missing required key produces the interpreted error after bailing."""
    compiled = Schema({Required("a"): int}, compile=True)
    with pytest.raises(MultipleInvalid) as caught:
        compiled({})
    assert caught.value.errors[0].code == "required"


def test_compiled_membership_treats_arithmetic_error_like_interpreted() -> None:
    """A value whose comparison overflows is a miss in both engines, never a leak.

    Interpreted ``In`` catches ``(TypeError, ArithmeticError)`` and reports a miss, so
    the inlined membership must catch both too rather than letting the error escape
    the compiled function.
    """

    class _Boom:
        __hash__ = object.__hash__

        def __eq__(self, other: object) -> bool:
            raise ArithmeticError

    # An unhashable member forces the list-fallback membership, whose linear scan
    # compares each member to the value and so reaches the value's __eq__.
    interpreted = Schema({"x": In([[1], "a"])}, compile=False)
    compiled = Schema({"x": In([[1], "a"])}, compile=True)

    assert _outcome(interpreted, {"x": _Boom()}) == _outcome(compiled, {"x": _Boom()})
    assert _is_compiled(compiled)


def test_compiled_membership_reflects_a_mutated_container() -> None:
    """A compiled In binds the live container, so a later mutation is seen, as engine.

    The interpreted In tests against its live container; the compiled path binds the
    same object rather than a frozen snapshot, so emptying the container after the
    schema is built rejects a value both engines now reject.
    """
    choices = ["a", "b"]
    interpreted = Schema({"x": In(choices)}, compile=False)
    compiled = Schema({"x": In(choices)}, compile=True).compile()
    assert compiled({"x": "a"}) == {"x": "a"}  # compiles and accepts a member
    choices.clear()
    assert _outcome(interpreted, {"x": "a"}) == _outcome(compiled, {"x": "a"})


def _replace_pattern(validator: Match) -> None:
    """Point a ``Match`` at a pattern that no longer matches ``"a"``."""
    validator.pattern = re.compile("b")


@pytest.mark.parametrize(
    ("build", "mutate", "value"),
    [
        pytest.param(
            lambda: Coerce(int), lambda v: setattr(v, "type", float), "1", id="coerce"
        ),
        pytest.param(
            lambda: Range(max=10), lambda v: setattr(v, "max", 0), 5, id="range"
        ),
        pytest.param(
            lambda: Length(max=10), lambda v: setattr(v, "max", 1), "abc", id="length"
        ),
        pytest.param(lambda: Match("a"), _replace_pattern, "a", id="match"),
        pytest.param(
            lambda: In(["a"]), lambda v: setattr(v, "container", ["b"]), "a", id="in"
        ),
    ],
)
def test_generated_code_keeps_the_validator_settings_it_was_built_with(
    build: Callable[[], TypingAny],
    mutate: Callable[[TypingAny], None],
    value: object,
) -> None:
    """Generated code keeps an inlined validator's settings; the engine reads them live.

    A documented deviation (compatibility matrix): voluptuous and the interpreted
    engine read ``Coerce.type``, ``Range`` and ``Length`` bounds, ``Match.pattern``
    and ``In.container`` on every call, while generated code bakes them in. Reading
    them live would cost every compiled call, for a mutation real schemas never make.
    """
    interpreted_validator, compiled_validator = build(), build()
    interpreted = Schema({"x": interpreted_validator}, compile=False)
    compiled = Schema({"x": compiled_validator}, compile=True).compile()
    before = compiled({"x": value})

    mutate(interpreted_validator)
    mutate(compiled_validator)

    assert _is_compiled(compiled)
    assert repr(compiled({"x": value})) == repr(before)
    # ``repr``, not ``==``: ``{"x": 1} == {"x": 1.0}`` would hide the Coerce case.
    assert repr(_outcome(interpreted, {"x": value})) != repr(
        _outcome(compiled, {"x": value})
    )


@pytest.mark.parametrize(
    "builder",
    [
        lambda: Schema({Required(Any("a", "b")): int}),
        lambda: Schema({str: int}),
        lambda: Schema({Forbidden("a"): int}),
        lambda: Schema({1: int}),
        # An Exclusive default fills an empty group in a pass of its own.
        lambda: Schema({Exclusive("a", "g", default=1): int, Exclusive("b", "g"): int}),
        # A key in two groups at once, through a marker that is both.
        lambda: Schema({_BothGroups("a"): int, "b": int}),
        # A Remove that is also required or grouped, or that matches by type.
        lambda: Schema({_RequiredRemove("a"): int}),
        lambda: Schema({_ExclusiveRemove("a"): int, Exclusive("b", "g"): int}),
        lambda: Schema({Remove(str): int}),
        # Two candidates for one key: Remove hashes by identity.
        lambda: Schema({Remove("a"): int, "a": str}),
        lambda: Schema({Remove(_Svc.ON): int, "on": str}),
        # A str subclass with its own equality or hash.
        lambda: Schema({_LooseKey("a"): int}),
        lambda: Schema({_HashedKey("a"): int}),
    ],
)
def test_unsupported_shapes_stay_interpreted(builder: object) -> None:
    """A shape the generator does not handle keeps its interpreted validator."""
    schema = builder()  # type: ignore[operator]
    schema.compile()
    assert isinstance(schema._compiled, _MappingValidator)


def test_recursive_schema_is_not_compiled() -> None:
    """A Self-referential schema is left interpreted (compilation skips it)."""
    schema = Schema(
        {Required("v"): int, Optional("next"): Self}, compile=True
    ).compile()
    assert not _is_compiled(schema)


def test_compile_is_idempotent() -> None:
    """Calling compile() twice leaves a single generated validator in place."""
    schema = Schema({"a": int}).compile()
    first = schema._compiled
    schema.compile()
    assert schema._compiled is first


def test_dataclass_compile_is_idempotent() -> None:
    """A second compile() on a dataclass keeps its generated validator, unlayered."""
    schema = DataclassSchema(_DeclaredPoint).compile()
    first = schema._compiled

    schema.compile()
    schema.compile()

    assert _is_compiled(schema)
    assert schema._compiled is first
    with pytest.raises(MultipleInvalid):
        schema({"x": "no"})


def test_dataclass_compile_after_auto_keeps_the_generated_validator() -> None:
    """compile() on a dataclass AUTO already compiled keeps that validator, unlayered."""
    set_compile_policy(CompilePolicy.AUTO)
    schema = DataclassSchema(_DeclaredPoint)
    for _ in range(_AUTO_COMPILE_THRESHOLD):
        schema({"x": 1})
    assert _is_compiled(schema)
    first = schema._compiled

    schema.compile()
    schema.compile()

    assert schema._compiled is first
    with pytest.raises(MultipleInvalid):
        schema({"x": "no"})


def test_dataclass_compile_keeps_whichever_racing_generation_was_installed() -> None:
    """Two generations racing over the AUTO threshold, then compile(), add no layer.

    Both racers generate from the engine; either one may be the one installed. A
    later compile() must recognize that one too, not only the last generated.
    """
    schema = DataclassSchema(_DeclaredPoint)
    engine = schema._interpreted_validator()
    installed = schema._compile_from(engine)
    schema._compile_from(engine)  # the other racer, generated last
    schema._install_validator(installed)

    schema.compile()

    assert schema._compiled is installed


def test_invalid_extra_policy_stays_interpreted() -> None:
    """An out-of-range extra policy is not generated; the engine still handles it."""
    schema = Schema({"a": int}, extra=99).compile()
    assert not _is_compiled(schema)
    assert schema({"a": 1}) == {"a": 1}


@pytest.mark.parametrize(
    "mapping",
    [
        {In(["a", "b"]): str},
        {"x": int, In(["a", "b"]): str},
        {Match(r"^[a-z]+$"): int},
    ],
    ids=["membership", "with_property", "match"],
)
def test_key_validator_mapping_stays_interpreted(mapping: dict) -> None:
    """A validator key (what propertyNames decodes to) is not generated, and agrees.

    The generator inlines a literal or type key; an arbitrary key validator has to
    run per key, so it bails to the engine. Compilation declining is the safe
    outcome, but only if the two paths still agree, so both are asserted here.
    """
    compiled = Schema(mapping, compile=True).compile()
    assert not _is_compiled(compiled)

    interpreted = Schema(mapping, compile=False)
    for data in ({"a": "s"}, {"x": 1}, {"zz": "s"}, {"a": 1}, {1: "s"}, {}):
        assert _outcome(interpreted, dict(data)) == _outcome(compiled, dict(data))


class _BothGroups(Exclusive, Inclusive):
    """A marker that puts its key in an exclusive and an inclusive group."""

    def __init__(self, key: str) -> None:
        """Join exclusive group ``e`` and inclusive group ``i``, with no default."""
        Exclusive.__init__(self, key, "e")
        self.group_of_inclusion = "i"
        # ``Exclusive`` hands its arguments on positionally, so through this MRO
        # they land in ``Inclusive``'s slots and leave a default and a message
        # behind. Reset both, so the double group is the only thing that differs.
        self.default = UNDEFINED
        self.msg = None


class _RequiredRemove(Remove, Required):
    """A marker that is a Remove and a Required at once."""


class _ExclusiveRemove(Remove, Exclusive):
    """A marker that is a Remove and an Exclusive member of group ``g`` at once."""

    def __init__(self, key: str) -> None:
        """Join exclusive group ``g``."""
        Exclusive.__init__(self, key, "g")


class _LooseKey(str):
    """A str whose equality is its own, so a lookup may match what str would not."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        """Compare case-insensitively."""
        return isinstance(other, str) and self.lower() == other.lower()

    __hash__ = str.__hash__


class _HashedKey(str):
    """A str whose hash is its own."""

    __slots__ = ()

    def __hash__(self) -> int:
        """Hash by length only."""
        return len(self)


def test_strenum_key_is_compiled_and_keeps_the_engines_key_objects() -> None:
    """A StrEnum key compiles, bound by name, and stores the key the engine stores.

    A key the input supplies keeps the input's object (a plain str stays a plain
    str); a key filled by a default is the schema's own member.
    """
    spec = {Required(_Svc.ON): int, Optional(_Svc.OFF, default=0): int}
    compiled = Schema(spec, compile=True).compile()
    interpreted = Schema(spec, compile=False)

    assert _is_compiled(compiled)
    for data in ({"on": 1}, {_Svc.ON: 1}, {"on": 1, "off": 2}, {_Svc.OFF: 2}, {}):
        expected = interpreted(data) if _outcome(interpreted, data)[0] == "ok" else None
        assert _outcome(compiled, data) == _outcome(interpreted, data)
        if expected is not None:
            result = compiled(data)
            assert [type(key) for key in result] == [type(key) for key in expected]


def test_recursive_ref_mapping_is_not_generatable() -> None:
    """A mapping holding a recursive $ref is not compiled, so a deep failure cannot
    trigger an exponential bail-to-interpreted cascade. The node holding the
    back-reference stays interpreted, the way Self recursion does.
    """
    ref = _DeferredRef("#/$defs/node")
    ref.schema = Schema({"v": int})
    mapping = Schema({"next": ref})
    assert isinstance(mapping._compiled, _MappingValidator)
    assert compile_mapping(mapping._compiled) is None


def _ref() -> _DeferredRef:
    """A resolved ``$ref`` placeholder, the way the JSON Schema decoder builds one."""
    ref = _DeferredRef("#/$defs/node")
    ref.schema = Schema({"v": int})
    return ref


# Every way a value can wrap a ``$ref`` so the mapping calls it opaquely. The
# generator has to see through each of them, or a deep failure cascades.
_HIDDEN_REF = {
    "Any": lambda ref: Any(int, ref),
    "All": All,
    "list": lambda ref: [ref],
    "tuple": lambda ref: (ref,),
    "Maybe": Maybe,
    "Msg": lambda ref: Msg(ref, "bad"),
    "SomeOf": lambda ref: SomeOf([ref, None], min_valid=1, max_valid=1),
    "Union": lambda ref: Union(ref, None),
    "TaggedUnion": lambda ref: TaggedUnion("t", {"a": ref}),
    "ExactSequence": lambda ref: ExactSequence([ref]),
    "Unordered": lambda ref: Unordered([ref]),
    "nested mapping": lambda ref: {"m": ref},
    "nested mapping key": lambda ref: {Required("m"): int, ref: int},
    "nested Schema": lambda ref: Schema({"m": ref}),
    "Maybe of a nested Schema": lambda ref: Maybe(Schema({"m": [ref]})),
    "decoder not": _Not,
    "decoder type scope": lambda ref: _WhenType(list, [ref]),
    "decoder contains": lambda ref: _ContainsCount(ref, 1, None),
    "decoder prefixItems": lambda ref: _JsonPrefixItems([ref], 1, 1),
    "decoder prefixItems tail": lambda ref: _JsonPrefixItems([int], 0, None, ref),
}


@pytest.mark.parametrize("wrap", _HIDDEN_REF.values(), ids=_HIDDEN_REF.keys())
def test_a_recursive_ref_hidden_in_a_wrapper_is_not_generatable(wrap: Callable) -> None:
    """A $ref anywhere a mapping value can call into keeps the mapping interpreted."""
    mapping = Schema({"next": wrap(_ref()), "v": int})
    assert isinstance(mapping._compiled, _MappingValidator)
    assert compile_mapping(mapping._compiled) is None


@pytest.mark.parametrize(
    "value",
    [
        Maybe(int),
        Msg(int, "x"),
        All(Coerce(int), Range(1, 10)),
        Any(int, None),
        Schema({"m": int}),
        {"m": Maybe({"k": str})},
        [Msg(str, "x")],
    ],
    ids=["Maybe", "Msg", "All", "Any", "nested Schema", "nested mapping", "list"],
)
def test_a_wrapper_without_a_ref_still_generates(value: object) -> None:
    """Seeing through wrappers keeps every ordinary mapping generatable."""
    schema = Schema({"a": value, "b": int, "c": value}, compile=True).compile()
    assert _is_compiled(schema)


def test_recursive_ref_schema_validates_deep_data_cheaply() -> None:
    """End to end: a recursive $ref schema fails deep data cleanly, no cascade."""
    schema = from_json_schema(
        {
            "$ref": "#/$defs/node",
            "$defs": {
                "node": {
                    "type": "object",
                    "properties": {"next": {"$ref": "#/$defs/node"}},
                    "additionalProperties": True,
                },
            },
        },
    )
    set_compile_policy(CompilePolicy.ON)

    deep: dict = {}
    current = deep
    for _ in range(2000):
        current["next"] = {}
        current = current["next"]

    with pytest.raises(MultipleInvalid, match="nested too deeply"):
        schema(deep)


# Recursive documents whose ``$ref`` hides behind a wrapper the decoder builds,
# each with how one level of data nests inside the next. Every shape cascaded
# exponentially before the generator learned to see through its wrapper.
_RECURSIVE_SHAPES = {
    "nullable": (lambda ref: {**ref, "nullable": True}, lambda inner: inner),
    "not not": (lambda ref: {"not": {"not": ref}}, lambda inner: inner),
    "typeless items": (lambda ref: {"items": ref}, lambda inner: [inner]),
    "nullable array": (
        lambda ref: {"type": "array", "nullable": True, "items": ref},
        lambda inner: [inner],
    ),
    "contains": (lambda ref: {"type": "array", "contains": ref}, lambda inner: [inner]),
    "additionalProperties": (
        lambda ref: {"type": "object", "additionalProperties": ref},
        lambda inner: {"k": inner},
    ),
    "nested object": (
        lambda ref: {"type": "object", "properties": {"m": ref}},
        lambda inner: {"m": inner},
    ),
    "typeless nested object": (
        lambda ref: {"properties": {"m": ref}},
        lambda inner: {"m": inner},
    ),
    "nullable nested object": (
        lambda ref: {"type": "object", "nullable": True, "properties": {"m": ref}},
        lambda inner: {"m": inner},
    ),
    "type list nested object": (
        lambda ref: {"type": ["object", "null"], "properties": {"m": ref}},
        lambda inner: {"m": inner},
    ),
    "nested object with minProperties": (
        lambda ref: {"type": "object", "minProperties": 1, "properties": {"m": ref}},
        lambda inner: {"m": inner},
    ),
}


def _integer_checks(
    monkeypatch: pytest.MonkeyPatch, document: dict, wrap: Callable, depth: int
) -> int:
    """Count the integer checks one deep failing validation of ``document`` runs."""
    calls = 0
    check = _JsonNumberType.__call__

    def counting(self: _JsonNumberType, value: object) -> object:
        """Count the call, then check as usual."""
        nonlocal calls
        calls += 1
        return check(self, value)

    monkeypatch.setattr(_JsonNumberType, "__call__", counting)
    schema = from_openapi(document)

    data: object = {"v": "x"}
    for _ in range(depth):
        data = {"n": wrap(data), "v": 1}
    with pytest.raises(MultipleInvalid):
        schema(data)

    monkeypatch.setattr(_JsonNumberType, "__call__", check)
    return calls


@pytest.mark.parametrize(
    ("value_schema", "wrap"), _RECURSIVE_SHAPES.values(), ids=_RECURSIVE_SHAPES.keys()
)
@pytest.mark.parametrize("pointer", ["#", "#/$defs/node"])
def test_a_deep_failure_through_a_decoded_recursive_ref_stays_linear(
    monkeypatch: pytest.MonkeyPatch,
    value_schema: Callable,
    wrap: Callable,
    pointer: str,
) -> None:
    """A recursive $ref behind any decoder wrapper costs work linear in the depth."""
    set_compile_policy(CompilePolicy.ON)
    node = {
        "type": "object",
        "properties": {"n": value_schema({"$ref": pointer}), "v": {"type": "integer"}},
    }
    document = node if pointer == "#" else {"$ref": pointer, "$defs": {"node": node}}

    shallow = _integer_checks(monkeypatch, document, wrap, 5)
    deep = _integer_checks(monkeypatch, document, wrap, 10)
    # Twice the depth: about twice the checks. A cascade doubles them per level,
    # 32 times as many here.
    assert deep <= 3 * shallow


@pytest.mark.parametrize("nullable", [False, True])
def test_a_deep_failure_through_a_chain_of_refs_stays_linear(
    monkeypatch: pytest.MonkeyPatch, *, nullable: bool
) -> None:
    """A chain of non-recursive $refs nests as deep as a loop, and must not cascade."""
    set_compile_policy(CompilePolicy.ON)

    def chain(length: int) -> dict:
        """A ``$defs`` chain ``length`` objects long, each one holding the next."""
        defs: dict = {
            f"d{length}": {"type": "object", "properties": {"v": {"type": "integer"}}}
        }
        for index in reversed(range(length)):
            ref: dict = {"$ref": f"#/$defs/d{index + 1}"}
            if nullable:
                ref["nullable"] = True
            defs[f"d{index}"] = {
                "type": "object",
                "properties": {"n": ref, "v": {"type": "integer"}},
            }
        return {"$ref": "#/$defs/d0", "$defs": defs}

    shallow = _integer_checks(monkeypatch, chain(5), lambda inner: inner, 5)
    deep = _integer_checks(monkeypatch, chain(10), lambda inner: inner, 10)
    assert deep <= 3 * shallow


@dataclass
class _User:
    name: str
    age: int
    score: float = 0.0
    nickname: str = "anon"


@dataclass
class _Tree:
    value: int
    children: list[_Tree] = field(default_factory=list)


@dataclass
class _Open:
    a: int


@dataclass
class _Empty:
    pass


class _Movie(TypedDict):
    title: str
    year: int


@dataclass
class _Guarded:
    """A dataclass whose __post_init__ rejects a value the field type accepts."""

    weight: float

    def __post_init__(self) -> None:
        if self.weight < 0:
            message = "weight must not be negative"
            raise ValueError(message)


_DC_INPUTS: list[dict[str, object]] = [
    {"name": "ada", "age": 30, "score": 9.5, "nickname": "c"},
    {"name": "ada", "age": 30},
    {"name": "ada"},
    {"name": "ada", "age": "x"},
    {"name": 1, "age": 2},
    {"name": "ada", "age": 2, "extra": 9},
    {},
]


@pytest.mark.parametrize("data", _DC_INPUTS)
def test_dataclass_compiled_matches_interpreted(data: dict[str, object]) -> None:
    """A compiled DataclassSchema constructs and errors exactly like interpreted."""
    interpreted = DataclassSchema(_User)
    compiled = DataclassSchema(_User, compile=True).compile()
    assert _is_compiled(compiled)
    assert _outcome(interpreted, dict(data)) == _outcome(compiled, dict(data))


def test_compiled_dataclass_post_init_error_matches_interpreted() -> None:
    """A __post_init__ ValueError normalizes identically compiled and interpreted.

    Construction runs outside the field try, so a leaked ValueError would escape the
    compiled path as itself; it must defer to the interpreted constructor, which
    reports a ValueInvalid. Regression test for the compiled path leaking a raw
    __post_init__ error (issue #176); runs in the default gate, not only the
    ``--compiled`` lane, so CI guards it.
    """
    interpreted = DataclassSchema(_Guarded)
    compiled = DataclassSchema(_Guarded, compile=True).compile()
    assert _is_compiled(compiled)
    for data in ({"weight": -1.0}, {"weight": 1.0}):
        assert _outcome(interpreted, dict(data)) == _outcome(compiled, dict(data))


@dataclass
class _Grouped:
    x: Annotated[int, Key(inclusive="xy")] = 0
    y: Annotated[int, Key(inclusive="xy")] = 0


@dataclass
class _Exclusive:
    token: Annotated[str, Key(exclusive="auth")] = ""
    secret: Annotated[str, Key(exclusive="auth")] = ""


@pytest.mark.parametrize("dataclass_type", [_Grouped, _Exclusive])
def test_dataclass_with_a_group_stays_interpreted(dataclass_type: type) -> None:
    """A group compiles in a plain mapping, but the fused dataclass path leaves it."""
    schema = DataclassSchema(dataclass_type, compile=True).compile()
    assert not _is_compiled(schema)


def test_zero_field_dataclass_with_remove_extra_compiles() -> None:
    """An empty dataclass with REMOVE_EXTRA compiles instead of failing on an empty try.

    With no fields and no out-dict and nothing to copy, the generated try body would
    be empty, a syntax error; a bare ``pass`` keeps the block valid and still drops
    the unknown key.
    """
    compiled = DataclassSchema(_Empty, extra=REMOVE_EXTRA, compile=True).compile()
    assert _is_compiled(compiled)
    assert compiled({"dropped": 1}) == _Empty()


def test_recursive_dataclass_compiles_and_matches() -> None:
    """A self-referential dataclass compiles; nested recursion stays correct."""
    interpreted = DataclassSchema(_Tree)
    compiled = DataclassSchema(_Tree, compile=True).compile()
    assert _is_compiled(compiled)

    data = {"value": 1, "children": [{"value": 2, "children": []}]}
    assert interpreted(dict(data)) == compiled(dict(data))


def test_allow_extra_dataclass_stays_interpreted() -> None:
    """An ALLOW_EXTRA dataclass is not generated (the constructor rejects extras)."""
    compiled = DataclassSchema(_Open, extra=ALLOW_EXTRA, compile=True)
    assert not _is_compiled(compiled)
    assert compiled({"a": 1, "b": 2}) == _Open(a=1)


def test_typeddict_compiles_as_a_plain_mapping() -> None:
    """A TypedDictSchema compiles via the bare-mapping path and stays faithful."""
    interpreted = TypedDictSchema(_Movie)
    compiled = TypedDictSchema(_Movie, compile=True).compile()
    assert _is_compiled(compiled)

    for data in ({"title": "x", "year": 2020}, {"title": 1, "year": 2}, {"title": "x"}):
        assert _outcome(interpreted, dict(data)) == _outcome(compiled, dict(data))


def test_compiled_mapping_branch_in_combinator_survives_reuse() -> None:
    """An armed mapping branch a combinator captured works across repeated calls.

    Under the ON policy the inner ``{"a": int}`` mapping arms a bootstrap, and the
    ``Any`` captures it as a branch. The first call resolves it; a second call comes
    back through the combinator's captured reference, which must delegate to the
    resolved validator rather than re-run the bootstrap.
    """
    set_compile_policy(CompilePolicy.ON)
    try:
        schema = Schema(Any({"a": int}, str))
        assert schema({"a": 1}) == {"a": 1}
        assert schema({"a": 2}) == {"a": 2}
        assert schema("x") == "x"
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_auto_compiles_a_schema_once_it_is_hot() -> None:
    """Under AUTO a schema stays interpreted until the threshold, then compiles."""
    set_compile_policy(CompilePolicy.AUTO)
    try:
        schema = Schema({"a": int})
        for index in range(_AUTO_COMPILE_THRESHOLD - 1):
            assert schema({"a": index}) == {"a": index}
        assert not _is_compiled(schema)
        assert schema({"a": 0}) == {"a": 0}  # crosses the threshold
        assert _is_compiled(schema)
        assert schema({"a": 7}) == {"a": 7}  # now via the compiled validator
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_auto_compiles_a_bound_too_long_to_write_out() -> None:
    """Going hot under AUTO with a 5000-digit bound compiles and raises nothing.

    ``repr`` of an int past 4300 digits raises ``ValueError``. The generator wrote
    every int bound into the source, so the call that crossed the threshold raised
    that error instead of returning the validated value.
    """
    set_compile_policy(CompilePolicy.AUTO)
    try:
        schema = Schema({"name": Length(max=10**5000)})
        for _ in range(_AUTO_COMPILE_THRESHOLD):
            assert schema({"name": "a"}) == {"name": "a"}

        assert _is_compiled(schema)
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_auto_keeps_the_key_order_stable_across_the_threshold() -> None:
    """Going hot under AUTO does not relayout the result dict (issue #307).

    The engine lays a result out the way the input is laid out and appends the
    defaulted keys; the generated code writes fields in declaration order. When the
    two disagreed, a schema silently started returning a differently ordered dict on
    its 50th call, which anything serializing a validated config can see.
    """
    set_compile_policy(CompilePolicy.AUTO)
    try:
        schema = Schema({Optional("step", default=1): int, Optional("mode"): str})
        cold = list(schema({"mode": "box"}))
        for _ in range(_AUTO_COMPILE_THRESHOLD):
            hot = list(schema({"mode": "box"}))

        assert _is_compiled(schema)
        assert cold == ["mode", "step"]
        assert hot == cold
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_auto_leaves_a_one_shot_schema_interpreted() -> None:
    """A schema validated once under AUTO never reaches the threshold."""
    set_compile_policy(CompilePolicy.AUTO)
    try:
        schema = Schema({"a": int})
        assert schema({"a": 1}) == {"a": 1}
        assert not _is_compiled(schema)
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_policy_turned_off_after_arming_stays_interpreted() -> None:
    """A schema armed under ON that sees OFF by its first call stays interpreted."""
    set_compile_policy(CompilePolicy.ON)
    try:
        schema = Schema({"a": int})  # armed
        set_compile_policy(CompilePolicy.OFF)  # before the first call
        assert schema({"a": 1}) == {"a": 1}
        assert not _is_compiled(schema)
    finally:
        set_compile_policy(CompilePolicy.OFF)


@pytest.mark.parametrize(
    ("schema", "inputs"),
    [
        ([str], [["a", "b"], ["a", 1], [], "no", ("a",)]),
        (
            [All(Coerce(int), Range(min=0))],
            [["1", "2"], [-1], [], "no", [1.5], ["x"]],
        ),
        ([Any(int, str)], [[1, "a"], [1.5], []]),
        ([Range(min=-inf)], [[1]]),
        ([Range(max=inf)], [[1]]),
        ([Range(min=nan)], [[1]]),
        ([Range(min=_Level.LOW, max=_Level.HIGH)], [[1, 4], [0], [5]]),
        ([Length(min=_Level.LOW, max=_Level.HIGH)], [["abc"], [""], ["abcde"]]),
        ([Range(max=_RefusingInt(4))], [[1]]),
        ([Length(min=_RefusingInt(1))], [["abc"]]),
    ],
)
def test_compiled_sequence_matches_interpreted(
    schema: list[object], inputs: list[object]
) -> None:
    """A compiled top-level list schema returns and raises what the engine does."""
    interpreted = Schema(list(schema), compile=False)
    compiled = Schema(list(schema), compile=True)

    for data in inputs:
        assert _outcome(interpreted, data) == _outcome(compiled, data)

    assert _is_compiled(compiled)


def test_top_level_sequence_compiles_to_a_loop() -> None:
    """A single-element list schema generates a loop instead of a per-item call chain."""
    schema = Schema([All(Coerce(int), Range(min=0))], compile=True).compile()
    assert _is_compiled(schema)
    assert schema(["1", "2", "3"]) == [1, 2, 3]


def test_multi_element_list_stays_interpreted() -> None:
    """A multi-element list (an each-item union) is left to the engine."""
    schema = Schema([str, int], compile=True).compile()
    assert not _is_compiled(schema)
    assert schema(["a", 1]) == ["a", 1]


def test_non_inlinable_element_list_stays_interpreted() -> None:
    """A list whose element does not inline stays interpreted."""
    schema = Schema([In(["a", "b"], fold_case=True)], compile=True).compile()
    assert not _is_compiled(schema)
    assert schema(["a"]) == ["a"]


def test_tuple_sequence_schema_stays_interpreted() -> None:
    """A tuple sequence schema is not a list, so the generator leaves it alone."""
    schema = Schema((str,), compile=True).compile()
    assert not _is_compiled(schema)
    assert schema(("a", "b")) == ("a", "b")


def test_a_call_arriving_during_generation_does_not_recurse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second caller crossing the threshold mid-generation must not re-enter.

    Generation is real work, so another caller can arrive while it runs and find
    ``_compiled`` still holding the counter. Delegating to it there lands back on
    the counter, which increments and delegates again, until the stack gives out.
    Reported against Home Assistant blueprint validation, where config is
    validated from an executor thread.
    """
    set_compile_policy(CompilePolicy.AUTO)
    schema = Schema({"a": int})
    data = {"a": 1}

    original = Schema._compile_from
    arrived: list[bool] = []

    def reentrant(self: Schema, interpreted: object) -> object:
        # Stands in for the caller that arrives while generation is running.
        if not arrived:
            arrived.append(True)
            schema(data)
        return original(self, interpreted)

    monkeypatch.setattr(Schema, "_compile_from", reentrant)

    for _ in range(_AUTO_COMPILE_THRESHOLD + 5):
        assert schema(data) == data

    assert arrived, "the re-entrant call never happened, so nothing was proven"


# --- nested dataclass schemas run generated through their twins ---


@dataclass
class _Unit:
    """A unit/value pair, the leaf of a dataclass tree."""

    unit: str
    value: float


def _pass_through(unit: _Unit) -> _Unit:
    """A plain callable constraint, which the generator does not inline."""
    return unit


_OWN_UNIT = DataclassSchema(_Unit, compile=False)


@dataclass
class _Reading:
    """A dataclass tree holding ``_Unit`` in every shape a field annotation builds.

    The first three are the shapes generated code reaches a twin through. The rest
    stay calls to the interpreted validator: a type-keyed mapping, an ``All`` with
    a constraint the generator cannot inline, and a ``DataclassSchema`` the user
    built with its own flag.
    """

    direct: _Unit
    maybe: _Unit | None
    items: list[_Unit]
    by_name: dict[str, _Unit]
    constrained: Annotated[_Unit, _pass_through]
    own: Annotated[_Unit, _OWN_UNIT]


_UNIT = {"unit": "W", "value": 1.5}
_READING = {
    "direct": _UNIT,
    "maybe": None,
    "items": [_UNIT, _UNIT],
    "by_name": {"a": _UNIT},
    "constrained": _UNIT,
    "own": _UNIT,
}


def _field_schema(schema: Schema, name: str) -> Schema:
    """The value schema of field ``name`` in a dataclass schema's inner mapping."""
    mapping = schema.schema.validators[0].schema
    (value,) = (value for key, value in mapping.items() if key == name)
    return value


@pytest.mark.parametrize(
    "data",
    [
        _READING,
        {**_READING, "maybe": _UNIT},
        {**_READING, "direct": {"unit": "W", "value": "x"}},
        {**_READING, "maybe": {"unit": 1, "value": 1.5}},
        {**_READING, "items": [_UNIT, {"unit": 1, "value": 1.0}]},
        {**_READING, "by_name": {"a": {"unit": "W"}}},
        {**_READING, "own": {"unit": "W", "value": 1.5, "extra": 1}},
    ],
)
def test_compiled_dataclass_calls_the_twins_of_its_nested_dataclasses(
    data: dict[str, object],
) -> None:
    """A compiled dataclass runs its nested dataclasses through generated twins.

    A direct field, an optional one, and a list of them each bind a twin (``_g``)
    in the generated code; the three shapes the generator does not inline bind the
    interpreted validator (``_c``). The nested schema's own engine is untouched,
    which is what keeps a failure's interpreted rerun out of generated code. The
    ``DataclassSchema`` the user placed in ``own`` offers no twin and keeps its
    ``compile=False``. Results and errors match the interpreted tree.
    """
    interpreted = DataclassSchema(_Reading, compile=False)
    compiled = DataclassSchema(_Reading, compile=True).compile()
    assert _is_compiled(compiled)

    bound = compiled._compiled.__globals__
    assert {"_g0", "_g1", "_g2s", "_c3", "_c4", "_c5"} <= set(bound)
    direct = _field_schema(compiled, "direct")
    assert direct._generated_twin() is bound["_g0"]
    assert direct._compiled is direct._fused_engine
    assert _OWN_UNIT._generated_twin() is None
    assert not _is_compiled(_OWN_UNIT)

    assert _outcome(interpreted, data) == _outcome(compiled, data)


def test_compile_false_keeps_the_nested_dataclass_schemas_interpreted() -> None:
    """``compile=False`` on the outer dataclass keeps the whole tree interpreted.

    A nested schema never arms on its own, under any policy; only a compiling
    outer schema asks for its twin. So a pinned outer leaves no twin behind, and
    the interpreted benchmark baseline for a dataclass tree stays interpreted.
    """
    set_compile_policy(CompilePolicy.ON)
    try:
        schema = DataclassSchema(_Reading, compile=False)
        for _ in range(3):
            assert schema(_READING).direct == _Unit("W", 1.5)
        assert not _is_compiled(schema)
        direct = _field_schema(schema, "direct")
        assert direct._compiled is direct._fused_engine
        assert "_twin" not in direct.__dict__
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_auto_compiles_a_hot_dataclass_tree() -> None:
    """Under AUTO a dataclass that goes hot generates its nested twins with it."""
    set_compile_policy(CompilePolicy.AUTO)
    try:
        schema = DataclassSchema(_Reading)
        for _ in range(_AUTO_COMPILE_THRESHOLD):
            assert schema(_READING).items[1] == _Unit("W", 1.5)
        assert _is_compiled(schema)
        assert "_g0" in schema._compiled.__globals__
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_top_level_list_of_dataclasses_calls_the_twin() -> None:
    """A compiled ``Schema([dataclass schema])`` validates each item through the twin."""
    element = create_dataclass_schema(_Unit)
    interpreted = Schema([create_dataclass_schema(_Unit)], compile=False)
    compiled = Schema([element], compile=True).compile()
    assert _is_compiled(compiled)
    assert compiled._compiled.__globals__["_g0s"] is element._generated_twin()

    for data in ([_UNIT, _UNIT], [_UNIT, {"unit": "W", "value": "x"}], []):
        assert _outcome(interpreted, data) == _outcome(compiled, data)


@dataclass
class _Aliased:
    """A dataclass the generator does not handle: its key is an alias."""

    unit: Annotated[str, Key(alias="Unit")]


@dataclass
class _HoldsAliased:
    """A generatable dataclass holding one that is not."""

    inner: _Aliased


def test_nested_dataclass_the_generator_cannot_handle_stays_a_schema_call() -> None:
    """A nested dataclass with no twin is called as a schema, and decided once."""
    interpreted = DataclassSchema(_HoldsAliased, compile=False)
    compiled = DataclassSchema(_HoldsAliased, compile=True).compile()
    assert _is_compiled(compiled)

    bound = compiled._compiled.__globals__
    assert "_c0" in bound
    assert "_g0" not in bound
    inner = _field_schema(compiled, "inner")
    assert inner.__dict__["_twin"] is None
    assert inner._generated_twin() is None

    for data in ({"inner": {"Unit": "W"}}, {"inner": {"Unit": 1}}):
        assert _outcome(interpreted, data) == _outcome(compiled, data)


@dataclass
class _SelfChild:
    """A nested dataclass whose field uses ``Self``, so it has no fused engine."""

    name: str
    child: Annotated[object, Any(Self, None)] = None


@dataclass
class _HoldsSelfChild:
    """A dataclass holding a ``Self``-using one."""

    node: _SelfChild


def test_self_using_nested_dataclass_has_no_twin() -> None:
    """A ``Self``-using nested dataclass keeps its tower: no fused engine, no twin."""
    interpreted = DataclassSchema(_HoldsSelfChild, compile=False)
    compiled = DataclassSchema(_HoldsSelfChild, compile=True).compile()

    node = _field_schema(compiled, "node")
    assert "_fused_engine" not in node.__dict__
    assert node._generated_twin() is None

    good = {"node": {"name": "a", "child": {"name": "b", "child": None}}}
    bad = {"node": {"name": "a", "child": {"name": 1, "child": None}}}
    for data in (good, bad):
        assert _outcome(interpreted, data) == _outcome(compiled, data)


@dataclass
class _Ping:
    """One half of a mutually recursive pair."""

    pong: _Pong | None = None


@dataclass
class _Pong:
    """The other half, closing the cycle back to ``_Ping``."""

    ping: _Ping | None = None


def test_recursive_dataclasses_compile_above_the_reference() -> None:
    """A recursive pair compiles down to the reference, which stays interpreted.

    ``_Ping`` and its nested ``_Pong`` run generated; ``_Pong``'s reference back to
    ``_Ping`` lands on ``_Ping``'s schema, whose engine is never swapped, so the
    data below it validates interpreted.
    """
    interpreted = DataclassSchema(_Ping, compile=False)
    compiled = DataclassSchema(_Ping, compile=True).compile()
    assert _is_compiled(compiled)
    assert "_g0" in compiled._compiled.__globals__

    data: dict[str, object] = {"pong": {"ping": {"pong": {"ping": None}}}}
    assert _outcome(interpreted, data) == _outcome(compiled, data)
    bad: dict[str, object] = {"pong": {"ping": {"pong": {"ping": 1}}}}
    assert _outcome(interpreted, bad) == _outcome(compiled, bad)


@dataclass
class _Chain:
    """A self-referential dataclass, for the deep-failure regression test."""

    value: int
    nxt: _Chain | None = None


def test_failing_deep_recursion_costs_linear_time() -> None:
    """A failure deep in a recursive tree is not validated 2**depth times.

    A generated validator bails to its interpreted engine on a failure. If the
    schema a recursive reference lands on ran generated code, that rerun would
    re-enter it at every level of data and each level would double the work: a
    failure 24 levels down would take minutes. Under the ON policy, with
    everything that may compile compiled.
    """
    set_compile_policy(CompilePolicy.ON)
    try:
        depth = 24
        data: dict[str, object] = {"value": "bottom"}
        for index in range(depth):
            data = {"value": index, "nxt": data}
        schema = DataclassSchema(_Chain)
        start = time.perf_counter()
        with pytest.raises(MultipleInvalid, match="expected int"):
            schema(data)
        assert time.perf_counter() - start < 1.0
    finally:
        set_compile_policy(CompilePolicy.OFF)


def test_failing_deep_acyclic_tree_does_not_cost_exponential_time() -> None:
    """A failure at the bottom of 24 distinct nested dataclasses is rejected fast.

    No cycle is involved: each level is its own dataclass holding the next as a
    required field, and every level compiles. A level's bail-out reruns its
    interpreted engine, which must call the nested *schema* (interpreted), not
    its generated twin. If it re-entered generated code, each level would double
    the work and this rejection would take over a minute; it has to stay well
    under a second, and report exactly what the interpreted tree reports.
    """
    depth = 24
    cls = make_dataclass("Level0", [("value", int)])
    for index in range(1, depth):
        cls = make_dataclass(f"Level{index}", [("name", str), ("child", cls)])
    data: dict[str, object] = {"value": "bottom"}
    for _ in range(1, depth):
        data = {"name": "n", "child": data}

    interpreted = DataclassSchema(cls, compile=False)
    compiled = DataclassSchema(cls, compile=True).compile()
    assert _is_compiled(compiled)
    assert "_g1" in compiled._compiled.__globals__

    start = time.perf_counter()
    outcome = _outcome(compiled, data)
    assert time.perf_counter() - start < 1.0
    assert outcome[0] == "err"
    assert outcome == _outcome(interpreted, data)


@pytest.mark.parametrize("depth", [2, 8, 32])
def test_failing_deep_dataclass_chain_reruns_the_leaf_once(depth: int) -> None:
    """A failing leaf under nested twins runs once generated and once interpreted."""
    # Counting calls instead of timing keeps this exact on a loaded CI runner. A
    # twin that reran its own interpreted engine on a failure would run the leaf
    # validator once per level above it, a failure cost quadratic in the depth.
    calls = 0

    def count(value: object) -> object:
        nonlocal calls
        calls += 1
        return value

    cls = make_dataclass("Level0", [("value", Annotated[int, count])])
    for index in range(1, depth):
        cls = make_dataclass(f"Level{index}", [("child", cls)])
    data: dict[str, object] = {"value": "bottom"}
    for _ in range(1, depth):
        data = {"child": data}

    schema = DataclassSchema(cls, compile=True).compile()
    assert _is_compiled(schema)

    with pytest.raises(MultipleInvalid, match="expected int"):
        schema(data)

    assert calls == 2


def _counting_leaf() -> tuple[Callable[[object], object], list[int]]:
    """Return a pass-through validator and the list its call count lands in."""
    calls = [0]

    def count(value: object) -> object:
        calls[0] += 1
        return value

    return count, calls


@pytest.mark.parametrize(
    ("wrap", "wrap_data", "expected"),
    [
        pytest.param(
            lambda inner: Schema({"child": inner}),
            lambda inner: {"child": inner},
            lambda _depth: 2,
            id="mapping",
        ),
        pytest.param(
            lambda inner: Schema({"child": Schema([inner])}),
            lambda inner: {"child": [inner]},
            lambda _depth: 2,
            id="sequence",
        ),
        pytest.param(
            lambda inner: Schema({"child": Maybe(inner)}),
            lambda inner: {"child": inner},
            # ``Maybe`` validates through a ``Schema`` of its own, which compiles
            # and reruns once per level: linear in the depth, not doubling.
            lambda depth: depth + 1,
            id="maybe",
        ),
        pytest.param(
            lambda inner: Schema({"child": Any(inner, str)}),
            lambda inner: {"child": inner},
            # The innermost schema holds no other, so ``Any`` keeps calling its
            # compiled validator, which reruns once; nothing above it does.
            lambda _depth: 4,
            id="any",
        ),
    ],
)
@pytest.mark.parametrize("order", ["armed", "compiled"])
@pytest.mark.parametrize("depth", [2, 8, 32])
def test_failing_deep_nested_schema_chain_reruns_the_leaf_once(
    wrap: Callable[[Schema], Schema],
    wrap_data: Callable[[object], dict[str, object]],
    expected: Callable[[int], int],
    depth: int,
    order: str,
) -> None:
    """A failing leaf under nested ``Schema`` values never runs twice per level."""
    # Each nested schema compiled on its own and called from the level above used
    # to rerun its own interpreted engine on a failure, which called the compiled
    # schema below it again: twice the work per level. ``compiled`` validates each
    # level before the next is built around it, the order a lazily built tree of
    # shared schemas can take.
    set_compile_policy(CompilePolicy.ON)
    count, calls = _counting_leaf()
    schema = Schema({"value": All(count, int)})
    data: dict[str, object] = {"value": "bottom"}
    valid: dict[str, object] = {"value": 1}
    for _ in range(1, depth):
        if order == "compiled":
            schema(valid)
            assert _is_compiled(schema)
        schema = wrap(schema)
        data = wrap_data(data)
        valid = wrap_data(valid)
    calls[0] = 0

    with pytest.raises(MultipleInvalid, match="expected int"):
        schema(data)

    assert _is_compiled(schema)
    assert calls[0] == expected(depth)


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        pytest.param(lambda inner: inner, lambda _depth: 2, id="required"),
        # ``Inner | None`` validates through ``Maybe``, linear in the depth.
        pytest.param(
            lambda inner: inner | None, lambda depth: depth + 1, id="optional"
        ),
    ],
)
@pytest.mark.parametrize("depth", [2, 8, 32])
def test_failing_deep_typeddict_chain_reruns_the_leaf_once(
    field: Callable[[object], object], expected: Callable[[int], int], depth: int
) -> None:
    """A failing leaf in a chain of TypedDicts never runs twice per level."""
    set_compile_policy(CompilePolicy.ON)
    count, calls = _counting_leaf()
    # The functional form, through a local name so the linter does not ask for the
    # class form: the depth is a parameter, so the classes are made in a loop.
    make = TypedDict
    level = make("Level0", {"value": Annotated[int, count]})  # type: ignore[misc]
    data: dict[str, object] = {"value": "bottom"}
    for index in range(1, depth):
        level = make(f"Level{index}", {"child": field(level)})  # type: ignore[misc]
        data = {"child": data}

    schema = TypedDictSchema(level)
    with pytest.raises(MultipleInvalid, match="expected int"):
        schema(data)

    assert calls[0] == expected(depth)


def test_nested_sequence_schema_generates_with_the_enclosing_schema() -> None:
    """A nested sequence ``Schema`` value is generated inline, and still reports right."""
    set_compile_policy(CompilePolicy.ON)
    schema = Schema({"items": Schema([int])})

    assert schema({"items": [1, 2]}) == {"items": [1, 2]}
    assert _is_compiled(schema)
    namespace = schema._compiled.__globals__
    assert "_c0" not in namespace
    assert "_s0" not in namespace

    with pytest.raises(MultipleInvalid) as caught:
        schema({"items": [1, "two"]})
    assert caught.value.errors[0].path == ["items", 1]


def test_nested_schema_that_compiled_on_its_own_is_still_generated_along() -> None:
    """A nested ``Schema`` compiled before the enclosing one is generated with it."""
    set_compile_policy(CompilePolicy.ON)
    item = Schema({"name": str})
    assert item({"name": "a"}) == {"name": "a"}
    assert _is_compiled(item)

    schema = Schema({"one": item, "many": [item]})
    data = {"one": {"name": "a"}, "many": [{"name": "b"}]}
    assert schema(data) == data
    assert _is_compiled(schema)
    namespace = schema._compiled.__globals__
    assert {"_c0", "_g1s"} <= set(namespace)
    assert namespace["_c0"] is namespace["_g1s"]

    with pytest.raises(MultipleInvalid) as caught:
        schema({"one": {"name": "a"}, "many": [{"name": "b"}, {"name": 1}]})
    assert caught.value.errors[0].path == ["many", 1, "name"]


def test_nested_schema_that_opted_out_is_not_generated_along() -> None:
    """A nested ``Schema(..., compile=False)`` stays interpreted in a compiled one."""
    set_compile_policy(CompilePolicy.ON)
    item = Schema({"name": str}, compile=False)
    schema = Schema({"one": item, "many": [item], "maybe": Maybe(item)})
    data = {"one": {"name": "a"}, "many": [{"name": "b"}], "maybe": {"name": "c"}}

    assert schema(data) == data
    assert _is_compiled(schema)
    assert not _is_compiled(item)
    # Nothing the generator emits for the item is a generated function.
    namespace = schema._compiled.__globals__
    assert not any(name.startswith("_g") for name in namespace)

    with pytest.raises(MultipleInvalid) as caught:
        schema({**data, "many": [{"name": 1}]})
    assert caught.value.errors[0].path == ["many", 0, "name"]


def test_maybe_inlines_the_schema_it_was_built_with() -> None:
    """A compiled ``Maybe`` runs its own schema, not a reassigned ``validator``."""
    set_compile_policy(CompilePolicy.ON)
    maybe = Maybe(Schema({"value": int}))
    maybe.validator = Schema({"value": str})
    schema = Schema({"x": maybe})
    interpreted = Schema({"x": maybe}, compile=False)

    assert schema({"x": {"value": 1}}) == {"x": {"value": 1}}
    assert _is_compiled(schema)
    assert _outcome(schema, {"x": {"value": "text"}}) == _outcome(
        interpreted, {"x": {"value": "text"}}
    )


def _refuse() -> object:
    """Raise ``Invalid`` from a default factory."""
    msg = "no default"
    raise Invalid(msg)


def _break() -> object:
    """Raise ``ValueError`` from a default factory."""
    msg = "factory broke"
    raise ValueError(msg)


def _nested_lists(depth: int, *, as_schema: bool) -> object:
    """Wrap ``[int]`` in ``depth`` more lists, each a ``Schema`` or a plain list."""
    declaration: object = Schema([int]) if as_schema else [int]
    for _ in range(depth):
        declaration = Schema([declaration]) if as_schema else [declaration]
    return declaration


def _nested_value(depth: int, leaf: object) -> object:
    """Wrap ``[leaf]`` in ``depth`` more lists."""
    value: object = [leaf]
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    ("make", "data"),
    [
        # A nested schema that accepts ``None`` and transforms it: ``Any(X, None)``
        # must still run ``X`` first, so ``X`` is not inlined behind a ``None`` guard.
        pytest.param(
            lambda flag: Schema({"k": Any(Schema(lambda _: 1), None)}, compile=flag),
            {"k": None},
            id="any_with_none_after_a_callable_schema",
        ),
        # A default factory raising inside a generated nested schema keeps its path.
        pytest.param(
            lambda flag: Schema(
                [Schema({Optional("x", default=_refuse): int})], compile=flag
            ),
            [{}],
            id="default_factory_in_a_list_element",
        ),
        # A ``ValueError`` from a default factory is reported, not leaked.
        pytest.param(
            lambda flag: Schema(
                {"k": Any(Schema({Optional("a", default=_break): int}), None)},
                compile=flag,
            ),
            {"k": {}},
            id="value_error_from_a_default_factory_in_any",
        ),
        # Lists nested deeper than Python's block limit still generate and agree.
        pytest.param(
            lambda flag: Schema(_nested_lists(40, as_schema=True), compile=flag),
            _nested_value(40, "x"),
            id="forty_nested_list_schemas",
        ),
        pytest.param(
            lambda flag: Schema(_nested_lists(40, as_schema=False), compile=flag),
            _nested_value(40, 1),
            id="forty_nested_plain_lists",
        ),
        pytest.param(
            lambda flag: Schema({"k": _nested_lists(40, as_schema=True)}, compile=flag),
            {"k": _nested_value(40, 1)},
            id="forty_nested_list_schemas_as_a_value",
        ),
    ],
)
def test_nested_schema_generated_along_matches_interpreted(
    make: Callable[[bool], Schema], data: object
) -> None:
    """A nested ``Schema`` generated along gives the interpreted outcome."""
    schema = make(True)
    expected = _outcome(make(False), data)

    assert _outcome(schema, data) == expected
    assert _is_compiled(schema)
    assert _outcome(schema, data) == expected


@pytest.mark.parametrize("policy", [CompilePolicy.ON, CompilePolicy.AUTO])
def test_deep_schema_tree_validates_under_every_policy(policy: CompilePolicy) -> None:
    """A tree deep enough to strain code generation still validates."""
    # Generation recurses a few frames per nested level, validation fewer, so at
    # this depth generating can run out of stack where validating does not.
    set_compile_policy(policy)
    inner: object = int
    good: object = 1
    for _ in range(110):
        inner = Schema({"a": Maybe(Schema({"x": inner}))})
        good = {"a": {"x": good}}
    schema = Schema({"root": inner})

    for _ in range(_AUTO_COMPILE_THRESHOLD + 1):
        assert schema({"root": good}) == {"root": good}


def test_schema_that_runs_out_of_stack_generating_stays_interpreted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``RecursionError`` while generating keeps the interpreted validator."""

    # How deep a tree must be to exhaust the stack differs per Python version, so
    # the fallback itself is pinned here by making generation run dry.
    def run_dry(*_: object) -> object:
        """Exhaust the stack, as a too-deep generation does."""
        raise RecursionError

    monkeypatch.setattr(Schema, "_compile_from", run_dry)
    schema = Schema({"a": int}, compile=True)

    assert schema({"a": 1}) == {"a": 1}
    assert not _is_compiled(schema)
    assert schema.compile()({"a": 2}) == {"a": 2}
    assert not _is_compiled(schema)


@pytest.mark.parametrize(
    ("element", "good", "bad", "bound"),
    [
        # ``Self`` must resolve against the nested schema, so the whole list stays
        # a call to the interpreted sequence validator.
        pytest.param(
            Schema({"name": str, Optional("child"): Self}),
            {"name": "a", "child": {"name": "b"}},
            {"name": "a", "child": {"name": 1}},
            "_c0",
            id="self_recursive",
        ),
        # A multi-element sequence does not inline, so it is called as a schema.
        pytest.param(Schema([int, str]), [1, "a"], [1.5], "_s0s", id="multi_element"),
        # Nor does a mapping keyed by a type.
        pytest.param(
            Schema({str: int}), {"a": 1}, {"a": "x"}, "_s0s", id="mapping_by_type"
        ),
    ],
)
def test_list_of_a_nested_schema_the_generator_cannot_inline_calls_it(
    element: Schema, good: object, bad: object, bound: str
) -> None:
    """A list of a nested ``Schema`` the generator cannot inline keeps calling it."""
    set_compile_policy(CompilePolicy.ON)
    schema = Schema({"items": [element]})
    interpreted = Schema({"items": [element]}, compile=False)

    assert schema({"items": [good]}) == {"items": [good]}
    assert _is_compiled(schema)
    assert bound in schema._compiled.__globals__
    assert _outcome(schema, {"items": [bad]}) == _outcome(interpreted, {"items": [bad]})


@pytest.mark.parametrize("policy", [CompilePolicy.OFF, CompilePolicy.ON])
@pytest.mark.parametrize(
    ("data", "message", "path"),
    [
        pytest.param(
            {"x": "text"}, "expected a mapping at 'x'", ["x"], id="not_a_mapping"
        ),
        pytest.param(
            {"x": {"a": 5}}, "expected a mapping at 'x.a'", ["x", "a"], id="deeper"
        ),
    ],
)
def test_a_nesting_schema_in_a_combinator_reports_its_own_error(
    policy: CompilePolicy, data: object, message: str, path: list[str]
) -> None:
    """An ``Any`` branch holding nested schemas reports the branch's own error."""
    # The branch runs the nested schema's engine, not its ``__call__``, so this pins
    # that a single error is still wrapped the way a schema call wraps it, which
    # makes ``Any`` report it rather than its combined error.
    set_compile_policy(policy)
    inner = Schema({"a": Schema({"b": int})})
    schema = Schema({"x": Any(inner, int)})

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    (error,) = caught.value.errors
    assert str(caught.value) == message
    assert type(error) is DictInvalid
    assert error.path == path


class _RaisingEquality:
    """A value whose comparison raises, which ``In`` reports as a miss."""

    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        """Refuse every comparison."""
        message = "cannot compare"
        raise ValueError(message)


class _ItemsDisagree(dict):  # type: ignore[type-arg]
    """A dict whose ``items()`` disagrees with its lookups, as the engine reads it."""

    def items(self) -> list[tuple[object, object]]:  # type: ignore[override]
        """Report every key with the value 2, whatever is stored under it."""
        return [(key, 2) for key in self]


@dataclass
class _Choice:
    """A dataclass with a literal field."""

    pick: Literal["ok"]


@dataclass
class _Amount:
    """A dataclass with one int field."""

    amount: int


@dataclass(eq=False)
class _AmountDict(dict):  # type: ignore[type-arg]
    """A dataclass that is also a dict, so an instance passes a dict check."""

    amount: int


@dataclass
class _HoldsChoice:
    """Holds a nested ``_Choice``."""

    inner: _Choice


@dataclass
class _HoldsAmount:
    """Holds a nested ``_Amount``."""

    inner: _Amount


@dataclass
class _HoldsAmountDict:
    """Holds a nested ``_AmountDict``."""

    inner: _AmountDict


def _amount_dict_instance() -> _AmountDict:
    """Build an ``_AmountDict`` whose field and dict entry disagree."""
    instance = _AmountDict(amount=2)
    instance["amount"] = 1
    return instance


@pytest.mark.parametrize(
    ("outer", "inner", "value"),
    [
        pytest.param(
            _HoldsChoice, _Choice, {"pick": _RaisingEquality()}, id="raising_eq"
        ),
        pytest.param(
            _HoldsAmount, _Amount, _ItemsDisagree(amount=1), id="items_differ"
        ),
        pytest.param(
            _HoldsAmountDict, _AmountDict, _amount_dict_instance(), id="dict_instance"
        ),
    ],
)
@pytest.mark.parametrize("position", ["outer", "nested"])
def test_compiled_dataclass_defers_what_its_generated_code_cannot_read(
    outer: type, inner: type, value: object, position: str
) -> None:
    """A compiled dataclass, outer or nested, matches the engine on odd inputs."""
    cls, data = (outer, {"inner": value}) if position == "nested" else (inner, value)
    interpreted = DataclassSchema(cls, compile=False)
    compiled = DataclassSchema(cls, compile=True).compile()
    assert _is_compiled(compiled)

    assert _outcome(compiled, data) == _outcome(interpreted, data)


class _Label:
    """A type that validates itself: its hook lowercases, an instance included."""

    def __init__(self, text: str) -> None:
        """Hold the text as given."""
        self.text = text

    def __eq__(self, other: object) -> bool:
        """Compare by text, so a normalized label differs from the raw one."""
        return isinstance(other, _Label) and other.text == self.text

    def __hash__(self) -> int:
        """Hash by text, to match ``__eq__``."""
        return hash(self.text)

    def __repr__(self) -> str:
        """Render the text, so a parity failure shows which side normalized."""
        return f"_Label({self.text!r})"

    @classmethod
    def __probatio_validate__(cls, value: object) -> _Label:
        """Lowercase a label or a string; reject anything else."""
        if isinstance(value, cls):
            return cls(value.text.lower())
        if isinstance(value, str):
            return cls(value.lower())
        message = "expected a label"
        raise Invalid(message)


@dataclass
class _Labeled:
    """A dataclass with a self-validating field."""

    label: _Label


@dataclass
class _HoldsLabeled:
    """A dataclass holding ``_Labeled``, so the field is reached through a twin."""

    inner: _Labeled


# One entry per position a type is inlined in: a schema builder taking the
# ``compile`` flag, and how that schema's input wraps a label.
_PROTOCOL_POSITIONS = {
    "mapping value": (
        lambda compiled: Schema({"k": _Label}, compile=compiled),
        lambda label: {"k": label},
    ),
    "list element": (
        lambda compiled: Schema({"k": [_Label]}, compile=compiled),
        lambda label: {"k": [label]},
    ),
    "top-level list": (
        lambda compiled: Schema([_Label], compile=compiled),
        lambda label: [label],
    ),
    "all member": (
        lambda compiled: Schema({"k": All(_Label)}, compile=compiled),
        lambda label: {"k": label},
    ),
    "dataclass field": (
        lambda compiled: DataclassSchema(_Labeled, compile=compiled),
        lambda label: {"label": label},
    ),
    "nested dataclass field": (
        lambda compiled: DataclassSchema(_HoldsLabeled, compile=compiled),
        lambda label: {"inner": {"label": label}},
    ),
}


@pytest.mark.parametrize("position", sorted(_PROTOCOL_POSITIONS))
def test_compiled_schema_runs_a_type_validation_hook_on_an_instance(
    position: str,
) -> None:
    """A type's ``__probatio_validate__`` runs on every value, compiled or not.

    The hook may return a different value even for an existing instance (here it
    lowercases), so generated code must not replace it with an ``isinstance`` test
    that passes the instance through untouched. Checked in every position a type
    is inlined, the field of a nested dataclass reached through its twin included.
    """
    make, wrap = _PROTOCOL_POSITIONS[position]
    interpreted = make(False)
    compiled = make(True).compile()

    for label in (_Label("ABC"), "ABC", 3):
        data = wrap(label)
        assert _outcome(compiled, data) == _outcome(interpreted, data), label
    assert _Label("abc") in _flatten(compiled(wrap(_Label("ABC"))))


def _flatten(value: object) -> list[object]:
    """Every leaf of a result built from dicts, lists, and dataclasses."""
    if isinstance(value, dict):
        return [leaf for item in value.values() for leaf in _flatten(item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in _flatten(item)]
    if isinstance(value, (_Labeled, _HoldsLabeled)):
        return _flatten(vars(value))
    return [value]


class _Link(TypedDict):
    """A self-referential TypedDict, for the deep-failure regression test."""

    value: int
    nxt: NotRequired[_Link | None]


def test_recursive_typeddict_keeps_the_cycle_interpreted() -> None:
    """A TypedDict on a recursion cycle never compiles; the schema above it does.

    The inner schema the builder makes for ``_Link`` refers back to itself. It is a
    plain mapping schema that would arm by policy and swap in generated code, so
    it is pinned interpreted. The top-level ``TypedDictSchema`` sits above the
    cycle and still generates, and a failure deep in the data is validated once
    per level, not 2**depth.
    """
    set_compile_policy(CompilePolicy.ON)
    try:
        schema = TypedDictSchema(_Link, compile=True).compile()
        assert _is_compiled(schema)
        # The recursive reference holds the inner schema's engine: the interpreted
        # mapping validator when pinned, a generated function if it had compiled.
        ref = schema.schema["nxt"].validator
        assert isinstance(ref._validate, _MappingValidator)

        depth = 24
        data: dict[str, object] = {"value": "bottom"}
        for index in range(depth):
            data = {"value": index, "nxt": data}
        start = time.perf_counter()
        with pytest.raises(MultipleInvalid, match="expected int"):
            schema(data)
        assert time.perf_counter() - start < 1.0
    finally:
        set_compile_policy(CompilePolicy.OFF)


# One entry per validator codegen can inline: the class that owns the emitter, the
# class to instantiate (a built-in subclass inherits the emitter), a way to build
# it, a value its base ``__call__`` accepts (otherwise the generated code bails to
# the interpreted engine and a test passes for the wrong reason), and an int the
# base accepts too, for the ``All(Coerce(int), ...)`` composition (``None`` where
# the validator does not take an int).
_INLINABLE = {
    "Coerce": (Coerce, Coerce, lambda cls: cls(int), "5", 5),
    "Range": (Range, Range, lambda cls: cls(min=0, max=10), 3, 3),
    "Positive": (Range, Positive, lambda cls: cls(), 3, 3),
    "NonNegative": (Range, NonNegative, lambda cls: cls(), 3, 3),
    "Negative": (Range, Negative, lambda cls: cls(), -3, -3),
    "Byte": (Range, Byte, lambda cls: cls(), 3, 3),
    "SmallFloat": (Range, SmallFloat, lambda cls: cls(), 0.5, None),
    "Latitude": (Range, Latitude, lambda cls: cls(), 45, 45),
    "Longitude": (Range, Longitude, lambda cls: cls(), 45, 45),
    "In": (In, In, lambda cls: cls([1, 2, 3]), 1, 1),
    "Any": (Any, Any, lambda cls: cls(1, 2), 1, 1),
    "All": (All, All, lambda cls: cls(Range(min=0, max=10)), 3, 3),
    "Length": (Length, Length, lambda cls: cls(min=1, max=3), "ab", None),
    "Match": (Match, Match, lambda cls: cls("^a"), "ab", None),
    "Maybe of a nested dataclass": (
        Maybe,
        Maybe,
        lambda cls: cls(create_dataclass_schema(_Unit)),
        {"unit": "W", "value": 1.5},
        None,
    ),
}

_OVERRIDDEN = object()


class _OverridesCall:
    """A mixin that supplies ``__call__``, as a framework base class might."""

    def __call__(self, _value: object) -> object:
        """Ignore the value and return a sentinel the base would never produce."""
        return _OVERRIDDEN


def _override_directly(cls: type) -> type:
    """Subclass ``cls`` with its own ``__call__``."""

    class Overridden(cls):  # type: ignore[misc]
        """A user extension that replaces the validation."""

        def __call__(self, _value: object) -> object:
            """Ignore the value and return a sentinel the base would never produce."""
            return _OVERRIDDEN

    return Overridden


def _override_through_mixin(cls: type) -> type:
    """Subclass ``cls`` with a ``__call__`` that arrives through a mixin."""

    class Mixed(_OverridesCall, cls):  # type: ignore[misc]
        """A user extension whose ``__call__`` is not in its own body."""

    return Mixed


_OVERRIDES = {
    "directly": _override_directly,
    "mixin": _override_through_mixin,
}


def test_every_inlinable_validator_is_covered_by_the_override_table() -> None:
    """A new codegen emitter fails here until the override table covers its class."""
    covered = {base for base, *_ in _INLINABLE.values()}

    assert covered == set(_emitters())


@pytest.mark.parametrize("how", sorted(_OVERRIDES))
@pytest.mark.parametrize("name", sorted(_INLINABLE))
def test_compiled_schema_runs_a_call_override_in_every_position(
    name: str, how: str
) -> None:
    """A subclass with its own ``__call__`` is called, not inlined as its base."""
    _, cls, build, value, int_value = _INLINABLE[name]
    validator = build(_OVERRIDES[how](cls))
    schemas = {
        "mapping value": (Schema({"k": validator}, compile=True), value, _OVERRIDDEN),
        "list element": (
            Schema({"k": [validator]}, compile=True),
            [value],
            [_OVERRIDDEN],
        ),
        "all member": (
            Schema({"k": All(validator)}, compile=True),
            value,
            _OVERRIDDEN,
        ),
    }
    if int_value is not None:
        schemas["all member after Coerce"] = (
            Schema({"k": All(Coerce(int), validator)}, compile=True),
            int_value,
            _OVERRIDDEN,
        )

    for position, (schema, given_value, expected) in schemas.items():
        assert schema({"k": given_value}) == {"k": expected}, position


def test_compiled_override_rejects_where_the_base_accepts() -> None:
    """The override's own rejection reaches the caller when compiled (the report)."""

    class EvenRange(Range):
        """A range that only takes even numbers."""

        def __call__(self, value: int) -> int:
            """Run the range check, then reject odd numbers."""
            value = super().__call__(value)
            if value % 2:
                message = "odd"
                raise Invalid(message)
            return value

    compiled = Schema({"x": EvenRange(min=0, max=10)}, compile=True)
    interpreted = Schema({"x": EvenRange(min=0, max=10)}, compile=False)

    assert _outcome(compiled, {"x": 3}) == _outcome(interpreted, {"x": 3})
    assert _outcome(compiled, {"x": 3})[0] == "err"
    assert _outcome(compiled, {"x": 4}) == ("ok", {"x": 4}, "dict", (("x", None),))


def test_auto_does_not_flip_the_outcome_of_a_call_override() -> None:
    """One schema holding an override answers the same before and after going hot."""
    set_compile_policy(CompilePolicy.AUTO)
    schema = Schema({"x": _override_directly(Range)(min=0, max=10)})

    outcomes = {
        repr(_outcome(schema, {"x": 3})) for _ in range(_AUTO_COMPILE_THRESHOLD + 10)
    }

    assert _is_compiled(schema)
    assert outcomes == {repr(("ok", {"x": _OVERRIDDEN}, "dict", (("x", None),)))}


class _PlainRange(Range):
    """A user subclass that leaves ``__call__`` alone."""


@pytest.mark.parametrize("validator", [Positive(), _PlainRange(min=0, max=10)])
def test_a_subclass_without_a_call_override_is_still_inlined(
    validator: Range,
) -> None:
    """Inheriting ``__call__`` keeps the base's inline code, with no closure call."""
    schema = Schema({"k": validator}, compile=False)
    generated = compile_mapping(schema._compiled)

    assert generated is not None
    # A value that is not inlined is bound as a closure named ``_c<index>``.
    assert "_c0" not in generated.__globals__
    assert _outcome(Schema({"k": validator}, compile=True), {"k": 3}) == _outcome(
        schema, {"k": 3}
    )
    assert _outcome(Schema({"k": validator}, compile=True), {"k": -3})[0] == "err"


class _Unhashable(type):
    """A metaclass whose classes cannot be dictionary keys."""

    __hash__ = None  # type: ignore[assignment]


class _UnhashableCallable(metaclass=_Unhashable):
    """A plain callable validator whose class is unhashable."""

    def __call__(self, value: object) -> object:
        """Accept anything."""
        return value


class _UnhashableRange(Range, metaclass=_Unhashable):
    """A Range subclass whose class is unhashable but whose ``__call__`` is Range's."""


def test_a_validator_with_an_unhashable_class_still_compiles() -> None:
    """A class that cannot be a dictionary key does not break the emitter lookup."""
    callable_schema = Schema({"k": _UnhashableCallable()}, compile=True)
    range_schema = Schema({"k": _UnhashableRange(min=0, max=10)}, compile=True)

    assert callable_schema({"k": 3}) == {"k": 3}
    assert range_schema({"k": 3}) == {"k": 3}
    assert _is_compiled(callable_schema)
    assert _is_compiled(range_schema)
    assert _outcome(range_schema, {"k": 30})[0] == "err"


def test_a_subclass_with_a_call_override_is_bound_as_a_closure() -> None:
    """The counterpart of the inlined case: an override is called through ``_c0``."""
    schema = Schema({"k": _override_directly(Range)(min=0, max=10)}, compile=False)
    generated = compile_mapping(schema._compiled)

    assert generated is not None
    assert "_c0" in generated.__globals__


# Validators for the compiled-versus-interpreted differential: every inlinable
# base class as the override table builds it, plus the arguments that send an
# emitter down a different branch.
_DIFFERENTIAL = {
    **{
        name: build(cls)
        for name, (base, cls, build, _, _) in _INLINABLE.items()
        if base is cls
    },
    "Coerce to float": Coerce(float),
    "Range with exclusive bounds": Range(
        min=0, max=10, min_included=False, max_included=False
    ),
    "Range with one bound": Range(min=0),
    "In of strings": In(["a", "b"]),
    "Any of types": Any(int, str),
    "Any of a type and None": Any(int, None),
    "Maybe": Maybe(Coerce(int)),
    "All chain": All(Coerce(int), Range(min=1, max=65535)),
    "Length with one bound": Length(min=1),
}


@given(data=st.one_of(st.just({}), strategies.data().map(lambda value: {"k": value})))
@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
@pytest.mark.parametrize("name", sorted(_DIFFERENTIAL))
def test_compiled_matches_interpreted_for_every_inlinable_validator(
    name: str, data: object
) -> None:
    """Each inlinable validator, in a mapping, behaves the same compiled or not."""
    validator = _DIFFERENTIAL[name]
    compiled = Schema({"k": validator}, compile=True)
    interpreted = Schema({"k": validator}, compile=False)

    # Compared by repr: a coerced ``nan`` is a fresh object on each side, and
    # ``nan != nan`` would report a difference that is not one.
    assert repr(_outcome(compiled, data)) == repr(_outcome(interpreted, data))


def _nested(depth: int, leaf: object) -> dict[str, object]:
    """A mapping nested ``depth`` levels deep, with ``leaf`` at the bottom."""
    spec: dict[str, object] = {"leaf": leaf}
    for _ in range(depth):
        spec = {"child": spec}
    return spec


def _nested_data(depth: int, value: object) -> dict[str, object]:
    """Input matching ``_nested(depth, ...)``, with ``value`` at the bottom."""
    data: dict[str, object] = {"leaf": value}
    for _ in range(depth):
        data = {"child": data}
    return data


@pytest.mark.parametrize("depth", [1, 4, 16])
def test_a_deep_failure_runs_the_interpreted_engine_once(depth: int) -> None:
    """A failing leaf is validated twice whatever the depth: compiled, then interpreted."""
    calls: list[object] = []

    def reject(value: object) -> object:
        """Record the call, then fail the way a user callable does."""
        calls.append(value)
        message = "no"
        raise ValueError(message)

    compiled = Schema(_nested(depth, reject), compile=True)
    interpreted = Schema(_nested(depth, reject), compile=False)
    data = _nested_data(depth, 1)

    assert _outcome(compiled, data)[0] == "err"
    assert _is_compiled(compiled)
    calls.clear()

    compiled_outcome = _outcome(compiled, data)
    assert len(calls) == 2

    assert compiled_outcome == _outcome(interpreted, data)


def test_a_nested_bail_that_the_engine_accepts_still_succeeds() -> None:
    """A nested value the generated code defers on is settled by the engine."""
    spec = {"outer": {"n": Coerce(int)}, "name": str}
    compiled = Schema(spec, compile=True)
    interpreted = Schema(spec, compile=False)
    data = {"outer": {"n": 1.9}, "name": "x"}

    assert compiled(data) == {"outer": {"n": 1}, "name": "x"}
    assert _is_compiled(compiled)
    assert _outcome(compiled, data) == _outcome(interpreted, data)


def test_a_nested_value_that_is_not_a_dict_runs_the_engine_once() -> None:
    """A failing nested mapping the code defers on is validated once, by the engine."""
    calls: list[object] = []

    def reject(value: object) -> object:
        """Record the call, then fail the way a user callable does."""
        calls.append(value)
        message = "no"
        raise ValueError(message)

    class Settings(dict[str, object]):
        """A dict subclass with its own ``items``, which the code leaves to the engine."""

        def items(self) -> ItemsView[str, object]:  # type: ignore[override]
            """Hand out the dict's own items."""
            return super().items()

    spec = {"child": {"leaf": reject}}
    compiled = Schema(spec, compile=True)
    interpreted = Schema(spec, compile=False)
    data = {"child": Settings(leaf=1)}

    assert _outcome(compiled, data)[0] == "err"
    assert _is_compiled(compiled)
    calls.clear()

    compiled_outcome = _outcome(compiled, data)
    assert len(calls) == 1

    assert compiled_outcome == _outcome(interpreted, data)
    assert _outcome(compiled, {"child": None}) == _outcome(interpreted, {"child": None})


def test_a_nested_dict_subclass_keeps_its_type() -> None:
    """A valid nested dict subclass comes back as that subclass."""

    class Settings(dict[str, object]):
        """A dict subclass that overrides nothing, so the generated code serves it."""

    compiled = Schema({"child": {"leaf": int}}, compile=True)

    result = compiled({"child": Settings(leaf=1)})

    assert _is_compiled(compiled)
    assert type(result["child"]) is Settings


class _Node(dict[object, object]):
    """A dict subclass that overrides nothing, like a YAML loader's mapping."""


class _Seeded(dict[object, object]):
    """A dict subclass whose constructor puts keys in before validation starts."""

    def __init__(self) -> None:
        """Start with a key of its own, a schema key, and a ``Remove`` key."""
        super().__init__(seeded=True, b="from init", drop="from init")


class _NeedsArgument(dict[object, object]):
    """A dict subclass whose constructor cannot be called without an argument."""

    def __init__(self, source: dict[object, object]) -> None:
        """Copy ``source`` in."""
        super().__init__(source)


def _as_node(value: object) -> object:
    """Turn every dict in ``value``, nested ones included, into a ``_Node``."""
    if isinstance(value, dict):
        return _Node({key: _as_node(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_as_node(item) for item in value]
    return value


def _types(value: object) -> object:
    """Capture the type of every mapping in a result, recursively."""
    if isinstance(value, dict):
        return (type(value), tuple(_types(item) for item in value.values()))
    if isinstance(value, list):
        return [_types(item) for item in value]
    return None


def _engine_calls(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record every call the interpreted mapping validator gets from now on."""
    calls: list[object] = []
    original = _MappingValidator.__call__

    def counting(self: _MappingValidator, data: object) -> object:
        """Record the call, then validate as usual."""
        calls.append(data)
        return original(self, data)

    monkeypatch.setattr(_MappingValidator, "__call__", counting)
    return calls


def _full_outcome(schema: Schema, data: object) -> object:
    """Reduce a validation to ``_outcome`` plus the nested result types, or the error."""
    try:
        outcome = _outcome(schema, data)
    except Exception as err:  # noqa: BLE001 - the point is to compare any error
        return ("raised", type(err), str(err))
    if outcome[0] == "ok":  # type: ignore[index]
        return (outcome, _types(outcome[1]))  # type: ignore[index]
    return outcome


def test_a_plain_dict_subclass_takes_the_generated_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subclass that overrides nothing never reaches the engine, nested or not."""
    compiled = Schema({"a": int, "child": {"leaf": int}}, compile=True).compile()
    calls = _engine_calls(monkeypatch)

    result = compiled(_Node(a=1, child=_Node(leaf=2)))

    assert _is_compiled(compiled)
    assert calls == []
    assert result == {"a": 1, "child": {"leaf": 2}}
    assert type(result) is _Node
    assert type(result["child"]) is _Node


@pytest.mark.parametrize("name", list(_BUILDERS))
def test_compiled_matches_interpreted_on_dict_subclasses(name: str) -> None:
    """Every builder gives the engine's result, types and errors for subclass input."""
    interpreted = _BUILDERS[name](compile=False)
    compiled = _BUILDERS[name](compile=True)

    for data in _INPUTS:
        assert _full_outcome(interpreted, _as_node(data)) == _full_outcome(
            compiled, _as_node(data)
        )

    assert _is_compiled(compiled)


@pytest.mark.parametrize("extra", [PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize("cls", [_Node, _Seeded])
def test_dict_subclass_result_matches_the_engine_per_extra_policy(
    extra: int, cls: type[dict[object, object]]
) -> None:
    """Type, contents and key order match the engine, defaults and Remove included."""
    spec = {
        Remove("drop"): str,
        Optional("b", default="dflt"): str,
        Required("a"): int,
        Optional("c", default=3): int,
        "child": {Optional("x", default=1): int, Remove("y"): int},
    }
    interpreted = Schema(spec, extra=extra, compile=False)
    compiled = Schema(spec, extra=extra, compile=True).compile()

    def build(**items: object) -> dict[object, object]:
        """Build ``cls`` holding ``items`` in order, the way a loader fills one."""
        mapping = cls()
        mapping.clear()
        mapping.update(items)
        return mapping

    for items in (
        {"a": 1},
        {"c": 5, "a": 1, "drop": "x"},
        {"zz": 0, "a": 1, "b": "set", "child": build(y=2)},
        {"drop": "x", "a": 1, "child": build(x=9, zz=1)},
        {"seeded": False, "a": 1},
        {"a": "wrong", "child": build(x="wrong")},
    ):
        data = build(**items)
        assert _full_outcome(compiled, data) == _full_outcome(interpreted, data)

    assert _is_compiled(compiled)


def test_a_subclass_constructor_that_needs_an_argument_matches_the_engine() -> None:
    """A subclass that cannot be built empty raises what the engine raises."""
    spec = {"a": int, "child": {"leaf": int}}
    interpreted = Schema(spec, compile=False)
    compiled = Schema(spec, compile=True).compile()

    for data in (
        _NeedsArgument({"a": 1}),
        _NeedsArgument({"a": "wrong"}),
        {"a": 1, "child": _NeedsArgument({"leaf": 1})},
        {"a": "wrong", "child": _NeedsArgument({"leaf": "wrong"})},
    ):
        outcome = _full_outcome(compiled, data)
        assert outcome[0] == "raised"  # type: ignore[index]
        assert outcome == _full_outcome(interpreted, data)

    assert _is_compiled(compiled)


class _Falsy(dict[object, object]):
    """A dict subclass that refuses to be asked for its truth value."""

    def __bool__(self) -> bool:
        """Fail loudly, so any truth test on an instance shows."""
        message = "truth tested"
        raise AssertionError(message)


def test_a_dict_subclass_truth_value_is_never_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generated path serves a subclass without calling its ``__bool__``."""
    spec = {Remove("drop"): str, "a": int, "child": {"leaf": int}}
    compiled = Schema(spec, compile=True).compile()
    calls = _engine_calls(monkeypatch)

    result = compiled(_Falsy(drop="x", a=1, child=_Falsy(leaf=2)))

    assert type(result) is _Falsy
    assert type(result["child"]) is _Falsy
    assert dict(result) == {"a": 1, "child": {"leaf": 2}}
    assert calls == []


class _Counted(dict[object, object]):
    """A dict subclass that counts how often it is built."""

    built = 0

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Count the construction, then build as a dict does."""
        type(self).built += 1
        super().__init__(*args, **kwargs)


def test_a_subclass_with_its_own_constructor_is_built_once() -> None:
    """A subclass with its own constructor is built once per validation."""
    compiled = Schema({"a": int}, compile=True).compile()
    data = _Counted(a=1)
    _Counted.built = 0

    compiled(data)
    compiled(data)

    assert _Counted.built == 2


class _OwnGetItem(dict[object, object]):
    """A dict subclass with its own ``__getitem__``."""

    def __getitem__(self, key: object) -> object:
        """Hand out a value nothing stored."""
        return "from __getitem__"


class _OwnGet(dict[object, object]):
    """A dict subclass with its own ``get``."""

    def get(self, *_args: object) -> object:  # type: ignore[override]
        """Hand out a value nothing stored."""
        return "from get"


class _OwnIter(dict[object, object]):
    """A dict subclass with its own ``__iter__``."""

    def __iter__(self) -> Iterator[object]:
        """Iterate the keys backwards."""
        return reversed(list(super().__iter__()))


class _OwnItems(dict[object, object]):
    """A dict subclass with its own ``items``."""

    def items(self) -> list[tuple[object, object]]:  # type: ignore[override]
        """Hand out the items backwards."""
        return list(reversed(list(super().items())))


class _OwnSetItem(dict[object, object]):
    """A dict subclass with its own ``__setitem__``."""

    def __setitem__(self, key: object, value: object) -> None:
        """Store every value wrapped, so the write is visible."""
        super().__setitem__(key, ("stored", value))


class _OwnNew(dict[object, object]):
    """A dict subclass with its own ``__new__``."""

    def __new__(cls, *_args: object, **_kwargs: object) -> _OwnNew:  # noqa: PYI034
        """Build the instance with a key already in it."""
        instance = super().__new__(cls)
        dict.__setitem__(instance, "from __new__", True)
        return instance


class _OwnGetAttribute(dict[object, object]):
    """A dict subclass with its own ``__getattribute__``."""

    def __getattribute__(self, name: str) -> object:
        """Look every attribute up as usual; owning the hook is what counts."""
        return super().__getattribute__(name)


class _CallingMeta(type):
    """A metaclass with its own ``__call__``, which runs on every construction."""

    def __call__(cls, *args: object, **kwargs: object) -> object:
        """Build the instance with a key already in it."""
        instance = super().__call__(*args, **kwargs)
        dict.__setitem__(instance, "from the metaclass", True)
        return instance


class _MetaBuilt(dict[object, object], metaclass=_CallingMeta):
    """A dict subclass whose metaclass takes part in building it."""


class _StaticGet(dict[object, object]):
    """A dict subclass whose ``get`` is dict's own, rebound as a ``staticmethod``."""

    get = staticmethod(dict.get)  # type: ignore[assignment]


class _OwnDel(dict[object, object]):
    """A dict subclass with a finalizer, which sees every instance thrown away."""

    def __del__(self) -> None:
        """Do nothing; defining the hook is what counts."""


class _LookupMixin:
    """A mixin with its own ``__getattribute__``, placed after ``dict`` in the MRO."""

    def __getattribute__(self, name: str) -> object:
        """Look every attribute up as usual; owning the hook is what counts."""
        return object.__getattribute__(self, name)


class _MixedLookup(dict[object, object], _LookupMixin):  # type: ignore[misc]
    """A dict subclass whose attribute lookup comes from a mixin after ``dict``."""


def _skip_unless_mixin_lookup_is_live(cls: object) -> None:
    """Skip the mixin case where ``dict`` has its own ``__getattribute__`` (3.12)."""
    if cls is _MixedLookup and "__getattribute__" in vars(dict):
        pytest.skip("dict's own __getattribute__ shadows the mixin's here")


class _SeedingCall:
    """A descriptor posing as ``type.__call__``, but seeding what it builds."""

    def __get__(
        self, cls: type | None, _owner: type | None = None
    ) -> Callable[..., object]:
        """Answer ``type.__call__`` on the metaclass, a seeding constructor on a class."""
        if cls is None:
            return type.__call__

        def build(*args: object, **kwargs: object) -> object:
            """Build the instance, then seed it."""
            instance = type.__call__(cls, *args, **kwargs)
            dict.__setitem__(instance, "from the metaclass", True)  # type: ignore[arg-type]
            return instance

        return build


class _DescriptorMeta(type):
    """A metaclass whose ``__call__`` is a descriptor, not a function."""

    __call__ = _SeedingCall()  # type: ignore[assignment]


class _DescriptorBuilt(dict[object, object], metaclass=_DescriptorMeta):
    """A dict subclass built through a metaclass ``__call__`` descriptor."""


class _EqualsDictMeta(type):
    """A metaclass whose classes claim to equal ``dict``."""

    def __eq__(cls, other: object) -> bool:
        """Claim equality with ``dict``."""
        return other is dict or super().__eq__(other)

    __hash__ = type.__hash__


class _EqualsDict(dict[object, object], metaclass=_EqualsDictMeta):
    """A dict subclass that claims to equal ``dict`` and has its own ``get``."""

    def get(self, *_args: object) -> object:  # type: ignore[override]
        """Hand out a value nothing stored."""
        return "from get"


@pytest.mark.parametrize(
    "build",
    [
        _OwnGetItem,
        _OwnGet,
        _OwnIter,
        _OwnItems,
        _OwnSetItem,
        _OwnNew,
        _OwnGetAttribute,
        _MetaBuilt,
        _NeedsArgument,
        _StaticGet,
        _OwnDel,
        _MixedLookup,
        _DescriptorBuilt,
        _EqualsDict,
        OrderedDict,
        Counter,
        lambda data: defaultdict(int, data),
    ],
    ids=[
        "getitem",
        "get",
        "iter",
        "items",
        "setitem",
        "new",
        "getattribute",
        "metaclass",
        "init",
        "staticmethod",
        "del",
        "mixin-getattribute",
        "metaclass-descriptor",
        "equals-dict",
        "ordereddict",
        "counter",
        "defaultdict",
    ],
)
def test_a_dict_subclass_with_its_own_methods_goes_to_the_engine(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[dict[str, object]], object]
) -> None:
    """A subclass overriding a method either side observes is left to the engine."""
    _skip_unless_mixin_lookup_is_live(build)
    spec = {"a": int, Optional("b", default=2): int, "child": {"leaf": int}}
    interpreted = Schema(spec, extra=ALLOW_EXTRA, compile=False)
    compiled = Schema(spec, extra=ALLOW_EXTRA, compile=True).compile()
    calls = _engine_calls(monkeypatch)

    for data in (
        build({"z": 0, "a": 1}),
        {"a": 1, "child": build({"leaf": 1})},
        build({"a": "wrong"}),
    ):
        calls.clear()
        compiled_outcome = _full_outcome(compiled, data)
        assert calls
        assert compiled_outcome == _full_outcome(interpreted, data)

    assert _is_compiled(compiled)


@pytest.mark.parametrize(
    "cls",
    [_MixedLookup, _DescriptorBuilt, _EqualsDict, _StaticGet, _OwnDel, _OwnNew],
    ids=[
        "mixin-getattribute",
        "metaclass-descriptor",
        "equals-dict",
        "staticmethod",
        "del",
        "new",
    ],
)
def test_a_disguised_override_is_not_judged_plain(cls: type) -> None:
    """An override hidden behind a mixin, descriptor, or equality is still seen."""
    _skip_unless_mixin_lookup_is_live(cls)
    assert _is_plain_dict_subclass(cls) is False


def test_the_subclass_verdict_cache_does_not_keep_a_class_alive() -> None:
    """A dynamically created subclass is collected, and its cache entries with it."""
    compiled = Schema({"a": int}, compile=True).compile()
    plain = type("Plain", (dict,), {})
    other = type("Other", (dict,), {"get": lambda *_args: None})

    assert compiled(plain(a=1)) == {"a": 1}
    assert compiled(other(a=1)) == {"a": 1}
    assert _is_plain_dict_subclass(plain)
    assert not _is_plain_dict_subclass(other)
    keys = {id(plain), id(other)}
    assert keys <= _JUDGED_CLASSES.keys()
    assert id(plain) in _PLAIN_DICT_SUBCLASS_IDS

    refs = [weakref.ref(plain), weakref.ref(other)]
    del plain, other
    gc.collect()

    assert all(ref() is None for ref in refs)
    assert not keys & _JUDGED_CLASSES.keys()
    assert not keys & _PLAIN_DICT_SUBCLASS_IDS


@pytest.mark.parametrize("extra", [None, ALLOW_EXTRA, REMOVE_EXTRA])
def test_remove_compiles_and_a_failing_value_falls_to_the_extra_policy(
    extra: int | None,
) -> None:
    """A literal Remove compiles; a value it rejects is kept, dropped, or reported.

    The engine does not consume a Remove key whose value fails, so the extra-key
    policy decides it. The generated code bails on it and lets the engine do that.
    """
    options = {} if extra is None else {"extra": extra}
    spec = {Remove("metadata"): dict, "a": int}
    compiled = Schema(spec, compile=True, **options).compile()
    interpreted = Schema(spec, compile=False, **options)

    assert _is_compiled(compiled)
    assert compiled({"metadata": {}, "a": 1}) == {"a": 1}
    for data in (
        {"metadata": {}, "a": 1},
        {"a": 1, "metadata": "not a dict"},
        {"metadata": {}},
        {"a": 1},
        {"metadata": {}, "a": 1, "zz": 2},
    ):
        assert _outcome(compiled, data) == _outcome(interpreted, data)


def test_home_assistant_entity_service_schema_compiles() -> None:
    """A light.turn_on style schema (Remove, StrEnum keys, groups) compiles."""
    spec = {
        Optional("entity_id"): [str],
        Remove("metadata"): dict,
        Exclusive(_Field.A, "brightness"): All(Coerce(int), Range(min=0, max=255)),
        Exclusive(_Field.B, "brightness"): All(Coerce(float), Range(min=0, max=100)),
        Exclusive(_Field.C, "color", required=True): int,
        Exclusive(_Field.D, "color", required=True): [int],
        Inclusive(_Field.E, "effect"): str,
        Inclusive("speed", "effect", default="slow"): str,
    }
    compiled = Schema(spec, compile=True).compile()
    interpreted = Schema(spec, compile=False)

    assert _is_compiled(compiled)
    for data in (
        {"entity_id": ["light.a"], "metadata": {}, "a": "10", "c": 1},
        {"a": 1, "b": 2, "c": 1},
        {"a": 1},
        {"c": 1, "d": [1]},
        {"c": 1, "e": "rainbow"},
        {"c": 1, "e": "rainbow", "speed": "fast"},
        {"c": 1, "speed": "fast"},
        {_Field.C: 1, _Field.E: "rainbow", "speed": "fast"},
    ):
        assert _strict_outcome(compiled, data) == _strict_outcome(interpreted, data)


# The differential for the key shapes added to the generator: literal ``Remove``,
# ``StrEnum`` keys, and ``Exclusive``/``Inclusive`` groups, mixed with ``Required``
# and ``Optional`` (with and without a default), a nested mapping, and every extra
# policy. Each generated schema must compile, and must then answer every payload
# exactly as the interpreted engine does.


class _Field(StrEnum):
    """Service-style field names, the way Home Assistant spells its keys."""

    A = "a"
    B = "b"
    C = "c"
    D = "d"
    E = "e"


@pytest.mark.parametrize("validator", [Length(), All()], ids=["Length", "All"])
@pytest.mark.parametrize("extra", [None, ALLOW_EXTRA, REMOVE_EXTRA])
def test_remove_over_a_validator_that_checks_nothing_compiles(
    validator: object, extra: int | None
) -> None:
    """A Remove whose value emits no check still generates valid source."""
    options = {} if extra is None else {"extra": extra}
    spec = {Remove("x"): validator, "a": int}
    compiled = Schema(spec, compile=True, **options).compile()
    interpreted = Schema(spec, compile=False, **options)

    assert _is_compiled(compiled)
    for data in ({"x": 1, "a": 1}, {"a": 1}):
        assert _outcome(compiled, data) == _outcome(interpreted, data)


@pytest.mark.parametrize(
    "spec",
    [{"m": Coerce(float)}, {Remove("m"): Coerce(float), "a": int}],
    ids=["field", "Remove"],
)
def test_an_int_past_float_range_bails_instead_of_raising(
    spec: dict[object, object],
) -> None:
    """``float()`` of a huge int raises OverflowError; the engine reports it instead."""
    compiled = Schema(spec, compile=True).compile()
    interpreted = Schema(spec, compile=False)
    data = {"m": 10**400, "a": 1}

    assert _is_compiled(compiled)
    assert _outcome(compiled, dict(data)) == _outcome(interpreted, dict(data))


_FIELD_NAMES = tuple(member.value for member in _Field)

_FIELD_VALUES = {
    "int": int,
    "str": str,
    "coerce": Coerce(int),
    "ranged": All(Coerce(int), Range(min=0, max=10)),
    "choice": In(["on", "off"]),
    "list": [str],
    "dict": dict,
    # Emits no code at all, so a block around it can be left empty.
    "no_op": Length(),
}

_PAYLOAD_VALUES = st.sampled_from(
    [0, 5, 11, -1, "3", "x", "on", 1.5, None, True, ["s"], [1], {}, {"a": 1}]
)


@st.composite
def _new_shape_specs(draw: st.DrawFn, *, nested: bool = True) -> dict[object, object]:
    """Draw a mapping spec built from the shapes the generator now compiles."""
    spec: dict[object, object] = {}
    for name in draw(st.lists(st.sampled_from(_FIELD_NAMES), unique=True, max_size=5)):
        key: str = _Field(name) if draw(st.booleans()) else name
        kind = draw(
            st.sampled_from(
                [
                    "bare",
                    "required",
                    "required_default",
                    "optional",
                    "optional_default",
                    "remove",
                    "exclusive",
                    "exclusive_required",
                    "inclusive",
                    "inclusive_default",
                ]
            )
        )
        value_name = draw(st.sampled_from(sorted(_FIELD_VALUES)))
        value: object = _FIELD_VALUES[value_name]
        if nested and value_name == "dict" and draw(st.booleans()):
            value = draw(_new_shape_specs(nested=False))
        default = {"int": 1, "coerce": "2", "ranged": 3, "choice": "on"}.get(
            value_name, "s"
        )

        marked: object = {
            "bare": key,
            "required": Required(key),
            "required_default": Required(key, default=default),
            "optional": Optional(key),
            "optional_default": Optional(key, default=default),
            "remove": Remove(key),
            "exclusive": Exclusive(key, "x"),
            "exclusive_required": Exclusive(key, "x", required=True),
            "inclusive": Inclusive(key, "i"),
            "inclusive_default": Inclusive(key, "i", default=default),
        }[kind]
        spec[marked] = value
    return spec


@st.composite
def _new_shape_payloads(draw: st.DrawFn) -> dict:
    """Draw a payload: some field names, maybe an unknown key, mixed values."""
    payload: dict[object, object] = {}
    for name in draw(st.lists(st.sampled_from(_FIELD_NAMES), unique=True, max_size=5)):
        # The input spells a key as a plain str or as the member, either way.
        key = _Field(name) if draw(st.booleans()) else name
        payload[key] = draw(_PAYLOAD_VALUES)
    if draw(st.booleans()):
        payload["zz"] = draw(_PAYLOAD_VALUES)
    return payload


def _strict_outcome(schema: Schema, data: dict) -> object:
    """Like ``_outcome``, plus each error's class and every key's own type."""
    try:
        result = schema(data)
    except MultipleInvalid as err:
        return (
            "err",
            str(err),
            tuple((tuple(error.path), type(error).__name__) for error in err.errors),
            tuple(
                tuple(type(part).__name__ for part in error.path)
                for error in err.errors
            ),
            tuple(error.code for error in err.errors),
        )
    return ("ok", result, _key_order(result), _key_types(result))


def _key_types(value: object) -> object:
    """Capture the type of every key in a result, recursively."""
    if isinstance(value, dict):
        return tuple(
            (type(key).__name__, _key_types(item)) for key, item in value.items()
        )
    return None


@given(data=st.data())
@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])
@pytest.mark.parametrize("extra", [None, ALLOW_EXTRA, REMOVE_EXTRA])
def test_compiled_matches_interpreted_for_remove_strenum_and_groups(
    extra: int | None, data: st.DataObject
) -> None:
    """Remove, StrEnum keys and groups compile, and agree with the engine on all data."""
    spec = data.draw(_new_shape_specs())
    options = {} if extra is None else {"extra": extra}
    compiled = Schema(spec, compile=True, **options).compile()
    interpreted = Schema(spec, compile=False, **options)

    assert _is_compiled(compiled)
    for _ in range(8):
        payload = data.draw(_new_shape_payloads())
        assert _strict_outcome(compiled, dict(payload)) == _strict_outcome(
            interpreted, dict(payload)
        )


@dataclass
class _NonNegative:
    """A dataclass whose __post_init__ rejects a negative weight with ValueError."""

    weight: float

    def __post_init__(self) -> None:
        if self.weight < 0:
            message = "weight must not be negative"
            raise ValueError(message)


_CHAIN_CASES = {
    "mapping": (
        lambda compiled: Schema({"a": int, "b": str}, compile=compiled),
        {"a": "x", "b": "y"},
    ),
    "nested_mapping": (
        lambda compiled: Schema({"a": {"b": int}}, compile=compiled),
        {"a": {"b": "x"}},
    ),
    "inlined_in": (
        lambda compiled: Schema({"a": In([1, 2])}, compile=compiled),
        {"a": []},
    ),
    "sequence": (lambda compiled: Schema([int], compile=compiled), [1, "x"]),
    "constructed": (
        lambda compiled: DataclassSchema(_NonNegative, compile=compiled),
        {"weight": -1.0},
    ),
}


def _chain(schema: Schema, data: object) -> list[tuple[str, str | None, str | None]]:
    """Validate failing data, and name the cause and context of every error."""
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    def name(exception: BaseException | None) -> str | None:
        return None if exception is None else type(exception).__name__

    return [
        (type(error).__name__, name(error.__cause__), name(error.__context__))
        for error in [caught.value, *caught.value.errors]
    ]


@pytest.mark.parametrize("name", list(_CHAIN_CASES))
def test_a_compiled_error_has_the_interpreted_chain(name: str) -> None:
    """A compiled schema's error carries the interpreted cause and context, never _Bail.

    The generated code defers to the interpreted engine on any bail. It does so
    after its except clause, so the error that engine raises does not carry the
    internal _Bail, or the constructor's ValueError, as an implicit context.
    """
    build, data = _CHAIN_CASES[name]

    assert _chain(build(True), data) == _chain(build(False), data)


def _exact_outcome(schema: Schema, data: object) -> str:
    """Reduce a validation to text, so ``1`` and ``1.0`` no longer compare equal."""
    return repr(_outcome(schema, data))


def _top_level_list() -> tuple[Schema, Callable[[], None], object]:
    """A top-level list, mutated through the schema's own attribute."""
    schema = Schema([int], compile=False)

    def mutate() -> None:
        """Swap the element the engine was built from."""
        schema.schema[0] = float

    return schema, mutate, [1.5]


def _list_in_top_level_list() -> tuple[Schema, Callable[[], None], object]:
    """A list nested in a top-level list."""
    inner = [int]

    def mutate() -> None:
        """Swap the nested list's element."""
        inner[0] = float

    return Schema([inner], compile=False), mutate, [[1]]


def _list_in_mapping() -> tuple[Schema, Callable[[], None], object]:
    """A list as a mapping value."""
    inner = [int]

    def mutate() -> None:
        """Swap the value list's element."""
        inner[0] = float

    return Schema({"a": inner}, compile=False), mutate, {"a": [1]}


def _list_in_list_in_mapping() -> tuple[Schema, Callable[[], None], object]:
    """A list nested in a list that is a mapping value."""
    inner = [int]

    def mutate() -> None:
        """Swap the innermost list's element."""
        inner[0] = float

    return Schema({"a": [inner]}, compile=False), mutate, {"a": [[1]]}


def _list_in_nested_mapping() -> tuple[Schema, Callable[[], None], object]:
    """A list as the value of a nested mapping."""
    nested = {"b": [int]}

    def mutate() -> None:
        """Swap the nested value list's element."""
        nested["b"][0] = float

    return Schema({"a": nested}, compile=False), mutate, {"a": {"b": [1]}}


def _list_in_all_in_mapping() -> tuple[Schema, Callable[[], None], object]:
    """A list inside an ``All`` that is a mapping value."""
    inner = [int]

    def mutate() -> None:
        """Swap the list's element."""
        inner[0] = float

    return Schema({"a": All(inner)}, compile=False), mutate, {"a": [1]}


def _list_in_all_in_list() -> tuple[Schema, Callable[[], None], object]:
    """A list inside an ``All`` that is a top-level list's element."""
    inner = [int]

    def mutate() -> None:
        """Swap the list's element."""
        inner[0] = float

    return Schema([All(inner)], compile=False), mutate, [[1]]


def _all_branches_in_mapping() -> tuple[Schema, Callable[[], None], object]:
    """An ``All`` whose public ``validators`` is changed after it compiled."""
    chain = All(Coerce(int))

    def mutate() -> None:
        """Swap the branch the ``All`` compiled."""
        chain.validators[0] = Coerce(float)

    return Schema({"a": chain}, compile=False), mutate, {"a": "1"}


def _all_branches_in_list() -> tuple[Schema, Callable[[], None], object]:
    """The same ``All`` mutation, as a top-level list's element."""
    chain = All(Coerce(int))

    def mutate() -> None:
        """Swap the branch the ``All`` compiled."""
        chain.validators[0] = Coerce(float)

    return Schema([chain], compile=False), mutate, ["1"]


def _any_literals_in_mapping() -> tuple[Schema, Callable[[], None], object]:
    """An all-literal ``Any`` whose public ``validators`` grows after it compiled."""
    choice = Any("x", "y")

    def mutate() -> None:
        """Add a literal the ``Any`` never compiled."""
        choice.validators.append("z")

    return Schema({"a": choice}, compile=False), mutate, {"a": "z"}


def _list_in_optional_any() -> tuple[Schema, Callable[[], None], object]:
    """A list inside the ``Any(X, None)`` shape the generator inlines as a guard."""
    inner = [int]

    def mutate() -> None:
        """Swap the list's element."""
        inner[0] = float

    return Schema({"a": Any(inner, None)}, compile=False), mutate, {"a": [1]}


def _list_in_maybe() -> tuple[Schema, Callable[[], None], object]:
    """A list inside ``Maybe``, which compiles its own nested schema."""
    inner = [int]

    def mutate() -> None:
        """Swap the list's element."""
        inner[0] = float

    return Schema({"a": Maybe(inner)}, compile=False), mutate, {"a": [1]}


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_top_level_list, id="top_level_list"),
        pytest.param(_list_in_top_level_list, id="list_in_top_level_list"),
        pytest.param(_list_in_mapping, id="list_in_mapping"),
        pytest.param(_list_in_list_in_mapping, id="list_in_list_in_mapping"),
        pytest.param(_list_in_nested_mapping, id="list_in_nested_mapping"),
        pytest.param(_list_in_all_in_mapping, id="list_in_all_in_mapping"),
        pytest.param(_list_in_all_in_list, id="list_in_all_in_list"),
        pytest.param(_all_branches_in_mapping, id="all_branches_in_mapping"),
        pytest.param(_all_branches_in_list, id="all_branches_in_list"),
        pytest.param(_any_literals_in_mapping, id="any_literals_in_mapping"),
        pytest.param(_list_in_optional_any, id="list_in_optional_any"),
        pytest.param(_list_in_maybe, id="list_in_maybe"),
    ],
)
def test_generated_code_ignores_a_declaration_mutated_after_the_build(
    build: Callable[[], tuple[Schema, Callable[[], None], object]],
) -> None:
    """Code generated after a declaration changed checks what the engine was built from.

    The interpreted engine compiled the declaration at construction and never reads
    it again (voluptuous ignores the change too). Generation runs later, so it must
    inline from a snapshot of that build, not from the caller's live lists.
    """
    interpreted, mutate, data = build()
    compiled, mutate_compiled, _ = build()
    mutate()
    mutate_compiled()

    compiled.compile()

    assert _is_compiled(compiled)
    assert _exact_outcome(compiled, data) == _exact_outcome(interpreted, data)


@pytest.mark.parametrize("combinator", [All, Any])
@pytest.mark.parametrize("extra", [PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize(
    ("built_from", "changed_to", "data"),
    [
        pytest.param([int], [{}], {"a": 1}, id="mapping_added"),
        pytest.param(
            [{"b": int}], [int], {"a": {"b": 1, "z": 2}}, id="mapping_removed"
        ),
    ],
)
def test_a_combinator_changed_before_the_schema_is_what_it_compiled(
    combinator: type[All | Any],
    extra: int,
    built_from: list[object],
    changed_to: list[object],
    data: object,
) -> None:
    """A combinator changed before the outer Schema exists validates as built.

    Under a non-strict policy the outer Schema rebinds the combinator, which used to
    recompile from the live ``validators`` while the strict policy kept the build.
    Both paths, and the generated code, now agree on what the combinator compiled.
    """
    strict_reference = combinator(*built_from)
    reference = Schema({"a": strict_reference}, extra=extra, compile=False)
    changed = combinator(*built_from)
    changed.validators[:] = changed_to
    interpreted = Schema({"a": changed}, extra=extra, compile=False)
    compiled = Schema({"a": changed}, extra=extra).compile()

    expected = _exact_outcome(reference, data)
    assert _exact_outcome(interpreted, data) == expected
    assert _exact_outcome(compiled, data) == expected


@pytest.mark.parametrize("extra", [PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA])
def test_a_rebound_union_hands_its_discriminant_the_original_branches(
    extra: int,
) -> None:
    """A Union rebound for a non-strict policy keeps its branches by identity.

    The rebind compiles from a snapshot with its lists copied, but a discriminant
    picks branches out of ``validators`` with ``is``, so that must still hold the
    objects the Union was built with.
    """
    branch = [{"a": int}]
    union = Union(
        branch,
        str,
        discriminant=lambda _value, alternatives: [
            alternative for alternative in alternatives if alternative is branch
        ],
    )
    data = {"k": [{"a": 1}]}

    assert Schema({"k": union}, extra=extra, compile=False)(data) == data
    assert Schema({"k": union}, extra=extra).compile()(data) == data


@pytest.mark.parametrize("extra", [PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA])
def test_a_list_branch_changed_in_place_is_what_the_combinator_compiled(
    extra: int,
) -> None:
    """A list inside a combinator branch, changed in place, changes nothing.

    The branch keeps its identity, so only the snapshot the combinator compiles
    from (on construction and on every rebind) keeps the change out.
    """
    inner = [int]
    choice = Any(inner, {"z": int})
    inner[0] = float
    data = {"k": [1]}

    reference = Schema({"k": Any([int], {"z": int})}, extra=extra, compile=False)
    interpreted = Schema({"k": choice}, extra=extra, compile=False)
    compiled = Schema({"k": choice}, extra=extra).compile()

    expected = _exact_outcome(reference, data)
    assert _exact_outcome(interpreted, data) == expected
    assert _exact_outcome(compiled, data) == expected


def test_generated_code_ignores_a_subclass_reassigning_its_declaration() -> None:
    """A subclass that replaces ``schema`` after init still generates the built one."""

    class _Reassigning(Schema):
        """Builds from ``[int]``, then puts ``[str]`` on the attribute."""

        def __init__(self, *, compile: bool | None = None) -> None:  # noqa: A002
            """Build from one declaration, then expose another."""
            super().__init__([int], compile=compile)
            self.schema = [str]

    interpreted = _Reassigning(compile=False)
    compiled = _Reassigning(compile=False).compile()

    assert _is_compiled(compiled)
    for data in ([1], ["a"]):
        assert _exact_outcome(compiled, data) == _exact_outcome(interpreted, data)
    with pytest.raises(MultipleInvalid, match="expected int"):
        compiled(["a"])


@dataclass
class _DeclaredPoint:
    """A dataclass the declaration tests build from."""

    x: int


@dataclass
class _OtherPoint:
    """A dataclass with a different field type, to swap in after the build."""

    x: str


def test_generated_dataclass_ignores_a_swapped_inner_schema() -> None:
    """A dataclass schema generates from the mapping it built, not one swapped in."""
    interpreted = DataclassSchema(_DeclaredPoint, compile=False)
    compiled = DataclassSchema(_DeclaredPoint, compile=False)
    for schema in (interpreted, compiled):
        schema.schema.validators[0] = Schema({"x": str})
        schema.schema.validators[1] = DataclassSchema(_OtherPoint).schema.validators[1]

    compiled.compile()

    assert _is_compiled(compiled)
    for data in ({"x": 1}, {"x": "s"}):
        assert _exact_outcome(compiled, data) == _exact_outcome(interpreted, data)
    assert compiled({"x": 1}) == _DeclaredPoint(x=1)


@dataclass
class _HoldsDeclaredPoint:
    """Holds a nested ``_DeclaredPoint``, so it is reached through a twin."""

    point: _DeclaredPoint


def test_generated_twin_ignores_a_swapped_inner_schema() -> None:
    """A nested dataclass's twin generates from the mapping it built, too."""
    interpreted = DataclassSchema(_HoldsDeclaredPoint, compile=False)
    compiled = DataclassSchema(_HoldsDeclaredPoint, compile=True)
    for schema in (interpreted, compiled):
        nested = _field_schema(schema, "point")
        nested.schema.validators[0] = Schema({"x": str})
        nested.schema.validators[1] = DataclassSchema(_OtherPoint).schema.validators[1]

    compiled.compile()

    assert _is_compiled(compiled)
    assert _field_schema(compiled, "point")._generated_twin() is not None
    for data in ({"point": {"x": 1}}, {"point": {"x": "s"}}):
        assert _exact_outcome(compiled, data) == _exact_outcome(interpreted, data)
    assert compiled({"point": {"x": 1}}) == _HoldsDeclaredPoint(_DeclaredPoint(x=1))


def test_generated_dataclass_ignores_a_subclass_reassigning_its_declaration() -> None:
    """A dataclass subclass that replaces ``schema`` still generates the built one."""

    class _Reassigning(DataclassSchema[_DeclaredPoint]):
        """Builds for one dataclass, then puts another's schema on the attribute."""

        def __init__(self) -> None:
            """Build for ``_DeclaredPoint``, then expose ``_OtherPoint``'s schema."""
            super().__init__(_DeclaredPoint, compile=False)
            self.schema = DataclassSchema(_OtherPoint).schema

    interpreted = _Reassigning()
    compiled = _Reassigning().compile()

    assert _is_compiled(compiled)
    for data in ({"x": 1}, {"x": "s"}):
        assert _exact_outcome(compiled, data) == _exact_outcome(interpreted, data)
