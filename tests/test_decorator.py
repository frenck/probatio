"""Tests for the ``probatio`` decorator: annotation-driven argument validation."""

from __future__ import annotations

import asyncio
import time
import typing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Annotated, NewType

import pytest

from probatio import (
    ALLOW_EXTRA,
    Coerce,
    Invalid,
    Length,
    MultipleInvalid,
    Range,
    Remove,
    Schema,
    SchemaError,
    decorator,
    probatio,
)


def test_infers_a_validator_from_each_annotation() -> None:
    """An annotated parameter is checked against its type."""

    @probatio
    def add(a: int, b: int) -> int:
        return a + b

    assert add(2, 3) == 5


def test_argument_failure_raises_multiple_invalid() -> None:
    """A parameter that fails its type raises, naming the parameter in the path."""

    @probatio
    def add(a: int, b: int) -> int:
        return a + b

    with pytest.raises(MultipleInvalid, match=r"at 'a'"):
        add("nope", 3)


def test_coerces_the_value_the_body_receives() -> None:
    """A coercing annotation hands the body the converted value."""

    @probatio
    def widen(value: Annotated[int, Coerce(int)]) -> int:
        return value

    assert widen("41") == 41


def test_unannotated_parameter_passes_through() -> None:
    """A parameter without an annotation is not validated."""

    @probatio
    def keep(value) -> object:  # type: ignore[no-untyped-def]
        return value

    marker = object()
    assert keep(marker) is marker


def test_self_is_skipped_on_a_method() -> None:
    """An unannotated ``self`` is left alone, so the decorator drops onto a method."""

    class Box:
        @probatio
        def scale(self, factor: Annotated[int, Range(min=0)]) -> int:
            return factor * 2

    assert Box().scale(3) == 6
    with pytest.raises(MultipleInvalid):
        Box().scale(-1)


def test_constraints_layer_after_the_type_check() -> None:
    """A ``constraints`` entry runs after the inferred type, like a dataclass rule."""

    @probatio({"name": Length(min=2)})
    def greet(name: str) -> str:
        return f"hi {name}"

    assert greet("ab") == "hi ab"
    with pytest.raises(MultipleInvalid, match="length"):
        greet("a")


def test_constraint_on_an_unannotated_parameter() -> None:
    """A constraint validates a parameter that has no annotation of its own."""

    @probatio({"value": Range(min=0)})
    def keep(value) -> object:  # type: ignore[no-untyped-def]
        return value

    assert keep(5) == 5
    with pytest.raises(MultipleInvalid):
        keep(-1)


def test_constraint_naming_an_unknown_parameter_is_a_schema_error() -> None:
    """A constraint for a parameter that does not exist is refused at decoration."""

    with pytest.raises(SchemaError, match="no such parameter"):

        @probatio({"nope": Range(min=0)})
        def f(value: int) -> int:
            return value


def test_constraint_on_a_variadic_parameter_is_a_schema_error() -> None:
    """A constraint targeting ``*args``/``**kwargs`` is refused, not silently dropped."""

    with pytest.raises(SchemaError, match="variadic"):

        @probatio({"rest": Range(min=0)})
        def f(*rest: int) -> int:
            return sum(rest)


def test_unresolved_return_annotation_is_ignored_when_return_off() -> None:
    """A return annotation that cannot resolve does not break decoration when off."""

    @probatio
    def f(value: int) -> Missing:  # type: ignore[name-defined]  # noqa: F821
        return value

    assert f(3) == 3


def test_unresolved_variadic_annotation_is_ignored() -> None:
    """An unresolved annotation on a skipped ``*args`` does not break decoration."""

    @probatio
    def f(value: int, *rest: Missing) -> int:  # type: ignore[name-defined]  # noqa: F821, ARG001
        return value

    assert f(3, "a", "b") == 3


def test_none_annotation_requires_none() -> None:
    """A parameter typed ``None`` must be ``None``; it is a schema, not "skip"."""

    @probatio
    def f(x: None) -> None:
        return x

    assert f(None) is None
    with pytest.raises(MultipleInvalid):
        f(5)


def test_none_constraint_requires_none() -> None:
    """A constraint of ``None`` is a real schema, not read as an absent entry."""

    @probatio({"value": None})
    def f(value) -> object:  # type: ignore[no-untyped-def]
        return value

    assert f(None) is None
    with pytest.raises(MultipleInvalid):
        f(5)


def test_return_validation_is_off_by_default() -> None:
    """Without ``returns`` the result is not validated, even with a return annotation."""

    @probatio
    def lies() -> int:
        return "not an int"  # type: ignore[return-value]

    assert lies() == "not an int"


def test_returns_true_validates_against_the_annotation() -> None:
    """``returns=True`` validates the result against the ``-> R`` annotation."""

    @probatio(returns=True)
    def clamp(value: int) -> Annotated[int, Range(min=0)]:
        return value

    assert clamp(5) == 5
    with pytest.raises(MultipleInvalid):
        clamp(-1)


def test_returns_true_without_annotation_is_a_schema_error() -> None:
    """``returns=True`` needs a return annotation to validate against."""

    with pytest.raises(SchemaError, match="return annotation"):

        @probatio(returns=True)
        def f(value: int):  # type: ignore[no-untyped-def]
            return value


def test_returns_schema_validates_against_it() -> None:
    """A schema passed as ``returns`` validates the result directly."""

    @probatio({"age": Range(min=0)}, returns=int)
    def age_of(age: int) -> int:
        return age

    assert age_of(30) == 30


def test_returns_false_is_off() -> None:
    """``returns=False`` skips result validation, like the default."""

    @probatio(returns=False)
    def lies() -> int:
        return "nope"  # type: ignore[return-value]

    assert lies() == "nope"


def test_var_positional_and_keyword_pass_through() -> None:
    """``*args`` and ``**kwargs`` carry no schema and reach the body untouched."""

    @probatio
    def collect(first: int, *rest: object, **options: object) -> tuple:
        return first, rest, options

    assert collect(1, "a", "b", x=9) == (1, ("a", "b"), {"x": 9})


def test_positional_only_parameter() -> None:
    """A positional-only parameter is validated and passed back positionally."""

    @probatio
    def f(value: Annotated[int, Coerce(int)], /) -> int:
        return value

    assert f("7") == 7


def test_keyword_only_parameter() -> None:
    """A keyword-only parameter is validated."""

    @probatio
    def f(*, value: Annotated[int, Range(min=0)]) -> int:
        return value

    assert f(value=3) == 3
    with pytest.raises(MultipleInvalid):
        f(value=-1)


def test_omitted_default_is_not_validated() -> None:
    """A parameter left to its default is not run through its schema."""

    @probatio
    def f(value: Annotated[int, Range(min=0)] = -1) -> int:
        return value

    assert f() == -1
    with pytest.raises(MultipleInvalid):
        f(-1)


def test_no_annotated_parameters_is_a_no_op_input() -> None:
    """A callable with nothing to validate still calls through cleanly."""

    @probatio
    def f(a, b) -> object:  # type: ignore[no-untyped-def]
        return (a, b)

    assert f(1, 2) == (1, 2)


def test_wrapped_attribute_skips_validation() -> None:
    """The original callable stays reachable through ``__wrapped__`` for trusted input."""

    @probatio
    def widen(value: Annotated[int, Coerce(int)]) -> int:
        return value

    assert widen.__wrapped__("41") == "41" * 1  # not coerced


@dataclass
class Point:
    """A point, used to test that a dataclass parameter is constructed."""

    x: int
    y: int


def test_dataclass_parameter_is_constructed() -> None:
    """A parameter typed as a dataclass validates a mapping into an instance."""

    @probatio
    def move(point: Point) -> int:
        return point.x + point.y

    assert move({"x": 1, "y": 2}) == 3


@dataclass
class Point3D(Point):
    """A dataclass with an inherited field, decorated as a whole."""

    z: int


def test_decorated_dataclass_validates_inherited_fields() -> None:
    """Decorating a dataclass validates its init, inherited fields included."""
    build = probatio(Point3D)

    assert build(x=1, y=2, z=3) == Point3D(1, 2, 3)
    with pytest.raises(MultipleInvalid, match="expected int at 'x'"):
        build(x="no", y=2, z=3)


def test_annotation_that_cannot_resolve_is_a_schema_error() -> None:
    """A name that never resolves is a SchemaError naming the parameter on call."""

    @probatio
    def f(value: DoesNotExist) -> int:  # type: ignore[name-defined]  # noqa: F821
        return value  # type: ignore[return-value]

    for _ in range(2):
        with pytest.raises(SchemaError, match="parameter 'value' of 'f'") as caught:
            f(1)
        assert type(caught.value) is SchemaError
        assert isinstance(caught.value.__cause__, NameError)


@probatio
def _uses_a_later_class(point: LaterPoint, scale: int) -> int:
    """Use a class defined below this function, resolved on the first call."""
    return (point.x + point.y) * scale


@probatio
async def _awaits_a_later_class(point: LaterPoint) -> int:
    """The coroutine form of the forward reference above."""
    return point.x


@probatio(returns=True)
def _returns_a_later_class(x: int) -> LaterPoint:
    """Return a class defined below this function, validated on the way out."""
    return LaterPoint(x, x)


@dataclass
class LaterPoint:
    """Defined after the functions that name it in their annotations."""

    x: int
    y: int


def test_forward_reference_resolves_on_the_first_call() -> None:
    """A class defined after the decorated function is picked up when it is called."""
    assert _uses_a_later_class({"x": 1, "y": 2}, 3) == 9
    assert _uses_a_later_class({"x": 1, "y": 1}, 1) == 2
    with pytest.raises(MultipleInvalid) as caught:
        _uses_a_later_class({"x": "a", "y": 1}, 1)
    assert caught.value.errors[0].path == ["point", "x"]


def test_forward_reference_on_a_coroutine_function() -> None:
    """A coroutine function defers the same way and is still awaited."""
    assert asyncio.run(_awaits_a_later_class({"x": 4, "y": 0})) == 4


def test_forward_reference_in_the_validated_return() -> None:
    """``returns=True`` with a return class defined later validates on the first call."""
    assert _returns_a_later_class(2) == LaterPoint(2, 2)


class _WatchedAnnotations:
    """A callable whose ``__annotations__`` records every write to it."""

    def __init__(self) -> None:
        """Start with no writes recorded."""
        self.writes: list[object] = []

    @property
    def __annotations__(self) -> dict[str, object]:  # type: ignore[override]
        """Annotate ``value`` as an int, with a return annotation left unvalidated."""
        return {"value": "int", "return": "int"}

    @__annotations__.setter
    def __annotations__(self, value: object) -> None:
        """Record the write instead of making it."""
        self.writes.append(value)

    def __call__(self, value: object) -> object:
        """Return the value."""
        return value


def test_decorating_never_writes_the_annotations() -> None:
    """Resolving the annotations reads them only, so no call can see them narrowed."""
    target = _WatchedAnnotations()
    checked = probatio(target)

    with pytest.raises(MultipleInvalid, match="expected int at 'value'"):
        checked("x")
    assert target.writes == []


@probatio
def _reads_a_raced_point(point: _RacedPoint) -> int:
    """Name a class defined below, so the first call builds the validators."""
    return point.x


def test_concurrent_first_calls_build_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """First calls racing on a deferred wrapper build its validators only once."""
    builds: list[object] = []
    build = decorator._build

    def slow_build(*args: typing.Any) -> typing.Any:
        builds.append(args)
        time.sleep(0.01)
        return build(*args)

    monkeypatch.setattr(decorator, "_build", slow_build)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_reads_a_raced_point, [{"x": n} for n in range(8)]))

    assert results == list(range(8))
    assert len(builds) == 1


@dataclass
class _RacedPoint:
    """Defined after the function in the race test names it."""

    x: int


def test_return_annotation_that_never_resolves_names_the_return() -> None:
    """A return annotation that never resolves is reported as the return."""

    @probatio(returns=True)
    def f(value: int) -> Missing:  # type: ignore[name-defined]  # noqa: F821
        return value

    with pytest.raises(SchemaError, match="the return of 'f'"):
        f(1)


def test_malformed_annotation_is_reported_even_beside_an_undefined_name() -> None:
    """A missing name does not hide a malformed annotation next to it at decoration."""

    def f(a: Missing, b: "int +") -> int:  # type: ignore[name-defined]  # noqa: ARG001, F821, F722
        return 1

    with pytest.raises(SchemaError, match="parameter 'b' of 'f'"):
        probatio(f)


@dataclass
class _UndefinedBase:
    """Declares a field whose annotation names nothing."""

    x: Missing  # type: ignore[name-defined]  # noqa: F821


@dataclass
class _ChildOfUndefinedBase(_UndefinedBase):
    """Adds a valid field to a base whose field does not resolve."""

    y: int


def test_inherited_field_that_does_not_resolve_names_its_base() -> None:
    """A decorated class whose base field does not resolve names that field and base."""
    checked = probatio(_ChildOfUndefinedBase)
    with pytest.raises(
        SchemaError,
        match=r"parameter 'x' of '_ChildOfUndefinedBase' \(declared on '_UndefinedBase'\)",
    ):
        checked(x=1, y=2)


def test_annotation_that_is_not_python_fails_at_decoration() -> None:
    """An annotation that is not a valid expression is still refused right away."""

    def f(value: "int +") -> int:  # noqa: F722
        return value  # type: ignore[no-any-return]

    with pytest.raises(SchemaError, match="cannot resolve the annotation of parameter"):
        probatio(f)


def test_a_validator_as_a_parameter_annotation_is_rejected() -> None:
    """A validator where a type belongs is a loud error, not silently accepted."""

    def f(x: Range(min=0, max=10)) -> int:  # type: ignore[valid-type]
        return x  # type: ignore[no-any-return]

    with pytest.raises(SchemaError, match="annotated with a validator"):
        probatio(f)


def test_a_validator_as_the_return_annotation_is_rejected() -> None:
    """A validator return annotation under returns=True is a loud error too."""

    def f(x: int) -> Range(min=0):  # type: ignore[valid-type]
        return x

    with pytest.raises(SchemaError, match="annotated with a validator"):
        probatio(returns=True)(f)


_UserId = NewType("_UserId", int)


def test_a_newtype_annotation_is_not_mistaken_for_a_validator() -> None:
    """A NewType is callable and not a type, yet a valid annotation, so it is kept."""

    @probatio
    def f(x: _UserId) -> int:
        return x

    assert f(5) == 5
    with pytest.raises(MultipleInvalid):
        f("not an int")


def test_empty_call_form() -> None:
    """``@probatio()`` with no arguments behaves like the bare form."""

    @probatio()
    def add(a: int, b: int) -> int:
        return a + b

    assert add(2, 3) == 5


def test_async_function_is_validated() -> None:
    """A coroutine function validates its arguments and coerces the same way."""

    @probatio
    async def widen(value: Annotated[int, Coerce(int)]) -> int:
        return value + 1

    assert asyncio.run(widen("9")) == 10


def test_async_argument_failure_raises() -> None:
    """A failing argument to a coroutine function raises before the body runs."""

    ran = False

    @probatio
    async def f(value: int) -> int:
        nonlocal ran
        ran = True
        return value

    with pytest.raises(MultipleInvalid):
        asyncio.run(f("nope"))
    assert ran is False


def test_async_return_validation() -> None:
    """``returns`` validates the awaited result of a coroutine function."""

    @probatio(returns=True)
    async def f(value: int) -> Annotated[int, Range(min=0)]:
        return value

    assert asyncio.run(f(4)) == 4
    with pytest.raises(MultipleInvalid):
        asyncio.run(f(-1))


def test_malformed_calls_raise_the_exact_signature_bind_errors() -> None:
    """A malformed call raises exactly what ``Signature.bind`` raises.

    The fast per-call binder detects each malformed-call class (too many
    positionals, an unknown or colliding keyword, a missing required argument)
    and delegates to ``Signature.bind`` for the error, so the message is the
    inspect one, never an invented variant.
    """

    @probatio
    def clamp(value: int, low: int = 0, *, high: int = 100) -> int:
        return min(max(value, low), high)

    with pytest.raises(TypeError, match="too many positional arguments"):
        clamp(1, 2, 3)
    with pytest.raises(TypeError, match="got an unexpected keyword argument 'nope'"):
        clamp(1, nope=2)
    with pytest.raises(TypeError, match="multiple values for argument 'value'"):
        clamp(1, value=2)
    with pytest.raises(TypeError, match="missing a required argument: 'value'"):
        clamp()


def test_positional_only_parameter_by_keyword_is_a_bind_error() -> None:
    """Passing a positional-only parameter by name raises the bind TypeError."""

    @probatio
    def head(items: list, /, count: int = 1) -> list:
        return items[:count]

    assert head([1, 2, 3], count=2) == [1, 2]
    # The exact wording moved between CPython versions (3.12: "'items' parameter
    # is positional only, but was passed as a keyword"; 3.13: "missing a required
    # positional-only argument: 'items'"), so match the stable part.
    with pytest.raises(TypeError, match=r"positional.only"):
        head(items=[1])


class ClientValueError(ValueError):
    """The exception a library raises for a caller mistake, in the tests below."""


def test_error_raises_the_given_exception_from_the_invalid() -> None:
    """An invalid argument raises ``error``, chained from the original failure."""

    @probatio(error=ClientValueError)
    def take(limit: Annotated[int, Range(min=0)]) -> int:
        return limit

    with pytest.raises(ClientValueError, match=r"at 'limit'") as exc_info:
        take(-1)

    assert isinstance(exc_info.value.__cause__, MultipleInvalid)
    assert exc_info.value.__cause__.path == ["limit"]
    assert take(5) == 5


def test_error_accepts_a_factory() -> None:
    """A callable ``error`` builds the exception from the ``Invalid``."""

    def build(invalid: Invalid) -> ClientValueError:
        return ClientValueError(f"bad argument: {invalid.path[0]}")

    @probatio(error=build)
    def take(limit: int) -> int:
        return limit

    with pytest.raises(ClientValueError, match="bad argument: limit"):
        take("ten")


def test_error_applies_to_a_coroutine_function() -> None:
    """A coroutine function raises ``error`` for an invalid argument too."""

    @probatio(error=ClientValueError)
    async def take(limit: Annotated[int, Range(min=0)]) -> int:
        return limit

    with pytest.raises(ClientValueError):
        asyncio.run(take(-1))


def test_error_applies_to_a_variadic_signature() -> None:
    """The reference binder, used for ``*args``, translates the failure as well."""

    @probatio(error=ClientValueError)
    def take(limit: int, *rest: object) -> int:
        return limit + len(rest)

    with pytest.raises(ClientValueError, match=r"at 'limit'"):
        take("ten", 1, 2)


def test_error_leaves_the_result_body_and_call_errors_alone() -> None:
    """Only argument validation is translated, everything else propagates as is."""

    @probatio(error=ClientValueError, returns=True)
    def take(limit: int) -> Annotated[int, Range(max=10)]:
        if limit == 0:
            message = "raised by the body"
            raise Invalid(message)
        return limit

    with pytest.raises(MultipleInvalid):
        take(11)
    with pytest.raises(Invalid, match="raised by the body") as exc_info:
        take(0)
    assert not isinstance(exc_info.value, ClientValueError)
    with pytest.raises(TypeError, match="missing a required argument"):
        take()  # type: ignore[call-arg]


def test_error_must_be_callable() -> None:
    """An ``error`` that cannot be called is refused when decorating."""
    with pytest.raises(SchemaError, match="error must be an exception class"):
        probatio(error="nope")  # type: ignore[arg-type]


def test_a_dict_annotation_rejects_keys_that_do_not_match() -> None:
    """The call-wide extra-key policy does not leak into a ``dict[K, V]`` parameter."""

    @probatio
    def take(mapping: dict[int, str]) -> dict[int, str]:
        return mapping

    assert take({1: "a"}) == {1: "a"}
    with pytest.raises(MultipleInvalid):
        take({"a": "b"})  # type: ignore[dict-item]


def test_a_dict_constraint_rejects_unknown_keys() -> None:
    """A raw dict constraint keeps the default extra-key policy."""

    @probatio({"mapping": {"a": int}})
    def take(mapping: dict[str, int]) -> dict[str, int]:
        return mapping

    assert take({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid):
        take({"a": 1, "other": 2})


def test_an_explicit_schema_constraint_keeps_its_own_extra_policy() -> None:
    """A ``Schema`` constraint with ``ALLOW_EXTRA`` still allows extra keys."""

    @probatio({"mapping": Schema({"a": int}, extra=ALLOW_EXTRA)})
    def take(mapping: dict[str, int]) -> dict[str, int]:
        return mapping

    assert take({"a": 1, "other": 2}) == {"a": 1, "other": 2}


def test_a_dict_result_schema_rejects_unknown_keys() -> None:
    """The result schema is not subject to the call-wide extra-key policy."""

    @probatio(returns={"a": int})
    def make() -> dict[str, int]:
        return {"a": 1, "other": 2}

    with pytest.raises(MultipleInvalid):
        make()


def test_a_dict_nested_in_a_list_annotation_rejects_keys_that_do_not_match() -> None:
    """The call-wide policy does not reach a mapping nested in a sequence either."""

    @probatio
    def take(rows: list[dict[int, str]]) -> list[dict[int, str]]:
        return rows

    assert take([{1: "a"}]) == [{1: "a"}]
    with pytest.raises(MultipleInvalid):
        take([{"a": "b"}])  # type: ignore[dict-item]


def test_a_dict_constraint_next_to_an_annotation_rejects_unknown_keys() -> None:
    """A dict constraint combined with an annotation keeps the default policy."""

    @probatio({"mapping": {"a": int}})
    def take(mapping: dict[str, object]) -> dict[str, object]:
        return mapping

    with pytest.raises(MultipleInvalid):
        take({"a": 1, "other": 2})


def test_a_dict_in_a_remove_element_keeps_the_default_extra_policy() -> None:
    """A mapping wrapped in a sequence ``Remove`` does not inherit the call's policy."""

    @probatio({"rows": [Remove({"a": int}), dict]})
    def take(rows):  # type: ignore[no-untyped-def]
        return rows

    # Only an exact ``{"a": int}`` is removed; a dict with another key is kept.
    assert take([{"a": 1}, {"a": 1, "other": 2}]) == [{"a": 1, "other": 2}]


def test_no_type_check_skips_annotation_validation() -> None:
    """A function marked ``@typing.no_type_check`` is not validated by its annotations."""

    @probatio
    @typing.no_type_check
    def echo(value: int) -> int:
        return value

    assert echo("x") == "x"
