"""Annotation forms that wrap a type, and the ones that cannot be validated.

``DataclassSchema``, ``TypedDictSchema``, and the ``probatio`` decorator share one
annotation translator. A PEP 695 type alias, a ``TypeVar``, ``Final[X]``, and
``ReadOnly[X]`` are unwrapped to what they stand for, everywhere an annotation can
nest. A form that would otherwise validate nothing (``typing.Self``, an
``Iterable[int]`` whose elements would go unchecked, a ``type[X]``, a
``NamedTuple``) is refused with a ``SchemaError`` when the schema is built.
"""

from __future__ import annotations

import sys
import typing
from collections import ChainMap, Counter, OrderedDict, defaultdict, deque
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
)
from dataclasses import dataclass, field
from typing import (
    Annotated,
    ClassVar,
    Final,
    LiteralString,
    NamedTuple,
    Never,
    NotRequired,
    ParamSpec,
    Required,
    Self,
    TypedDict,
    TypeGuard,
    TypeVar,
)

import pytest

from probatio import (
    Coerce,
    DataclassSchema,
    Invalid,
    Key,
    MultipleInvalid,
    Range,
    SchemaError,
    TypedDictSchema,
    probatio,
)

if sys.version_info >= (3, 13):
    from typing import ReadOnly, TypeIs

needs_read_only = pytest.mark.skipif(
    sys.version_info < (3, 13), reason="typing.ReadOnly and TypeIs are Python 3.13+"
)

type UserId = int
type Positive = Annotated[int, Range(min=1)]
type Pair[T] = tuple[T, T]
type Swapped[K, V] = dict[V, K]
type Identity[T] = T
type Fixed[T] = int
type Tree = list[Tree] | int
type GenericTree[T] = list[GenericTree[T]] | T
type Json = dict[str, Json] | list[Json] | str | int | float | bool | None
type Loop = Loop
type Unresolved = DoesNotExist  # type: ignore[name-defined]  # noqa: F821

Bounded = TypeVar("Bounded", bound=int)
Constrained = TypeVar("Constrained", int, str)
Free = TypeVar("Free")
ForwardBound = TypeVar("ForwardBound", bound="DoesNotExist")  # noqa: F821
Params = ParamSpec("Params")

type Callback[**P] = Callable[P, int]


def _lazy_bound[T: DoesNotExist]() -> None:  # type: ignore[name-defined]  # noqa: F821
    """Carry a PEP 695 TypeVar whose bound only fails when it is read."""


LazyBound = _lazy_bound.__type_params__[0]


@dataclass
class Child:
    """A nested dataclass, reached through an alias."""

    name: str


type Kids = list[Child]


@dataclass
class Inner:
    """A nested dataclass holding a refused field type."""

    items: Iterable[int]


class Point(NamedTuple):
    """A NamedTuple, which a schema refuses as a field type."""

    x: int
    y: int


# Type aliases


def test_type_alias_validates_as_its_value() -> None:
    """A PEP 695 alias of a plain type validates as that type."""

    @dataclass
    class User:
        id: UserId

    assert DataclassSchema(User)({"id": 7}).id == 7
    with pytest.raises(MultipleInvalid, match="expected int"):
        DataclassSchema(User)({"id": "x"})


def test_type_alias_keeps_annotated_validators() -> None:
    """An alias of an Annotated type keeps its inline validators."""

    @dataclass
    class Order:
        quantity: Positive

    assert DataclassSchema(Order)({"quantity": 3}).quantity == 3
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Order)({"quantity": 0})


def test_type_alias_nested_in_containers_and_unions() -> None:
    """An alias inside list, dict, a union, and Annotated is unwrapped too."""

    @dataclass
    class Basket:
        counts: list[Positive]
        by_name: dict[str, UserId]
        maybe: Positive | None = None
        coerced: Annotated[UserId, Coerce(int)] = 0

    schema = DataclassSchema(Basket)
    result = schema({"counts": [1, 2], "by_name": {"a": 1}, "coerced": "5"})
    assert result.coerced == 5
    for bad in (
        {"counts": [0], "by_name": {}},
        {"counts": [], "by_name": {"a": "x"}},
        {"counts": [], "by_name": {}, "maybe": -1},
    ):
        with pytest.raises(MultipleInvalid):
            schema(bad)


def test_generic_type_alias_substitutes_its_arguments() -> None:
    """A generic alias used as Pair[int] validates as tuple[int, int]."""

    @dataclass
    class Segment:
        ends: Pair[int]

    assert DataclassSchema(Segment)({"ends": [1, 2]}).ends == [1, 2]
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Segment)({"ends": [1, "x"]})


def test_generic_type_alias_substitutes_by_name_not_position() -> None:
    """Arguments map to the alias's parameters, whatever order the value uses them in."""

    @dataclass
    class Index:
        table: Swapped[str, int]

    assert DataclassSchema(Index)({"table": {1: "a"}}).table == {1: "a"}
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Index)({"table": {"a": 1}})


def test_generic_type_alias_whose_value_is_the_parameter() -> None:
    """``type Identity[T] = T`` used as Identity[int] validates as int."""

    @dataclass
    class Box:
        value: Identity[int]

    assert DataclassSchema(Box)({"value": 1}).value == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Box)({"value": "x"})


def test_generic_type_alias_that_ignores_its_parameter() -> None:
    """``type Fixed[T] = int`` validates as int, whatever it is given."""

    @dataclass
    class Box:
        value: Fixed[str]

    assert DataclassSchema(Box)({"value": 1}).value == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Box)({"value": "x"})


def test_generic_type_alias_with_unhashable_arguments() -> None:
    """An alias argument with unhashable Annotated metadata still builds."""

    @dataclass
    class Segment:
        ends: Pair[Annotated[int, []]]

    assert DataclassSchema(Segment)({"ends": [1, 2]}).ends == [1, 2]
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Segment)({"ends": ["x", 2]})


def test_generic_type_alias_with_wrong_argument_count_is_refused() -> None:
    """Pair[int, str] does not match ``type Pair[T]``, so the schema is refused."""

    @dataclass
    class Segment:
        ends: Pair[int, str]  # type: ignore[type-arg]

    with pytest.raises(SchemaError, match="do not match the alias's type parameters"):
        DataclassSchema(Segment)


def test_generic_type_alias_over_a_param_spec_is_refused() -> None:
    """An alias over a ParamSpec has no value type to substitute, so it is refused."""

    @dataclass
    class Handler:
        callback: Callback[[int]]

    with pytest.raises(SchemaError, match="field 'callback' of 'Handler'"):
        DataclassSchema(Handler)


def test_recursive_type_alias_validates_all_the_way_down() -> None:
    """``type Tree = list[Tree] | int`` validates nested lists of ints."""

    @dataclass
    class Forest:
        tree: Tree

    schema = DataclassSchema(Forest)
    assert schema({"tree": [1, [2, [3]]]}).tree == [1, [2, [3]]]
    with pytest.raises(MultipleInvalid):
        schema({"tree": [1, [2, ["x"]]]})


def test_recursive_type_alias_rejects_cyclic_data() -> None:
    """A self-containing list fails cleanly instead of overflowing the stack."""

    @dataclass
    class Forest:
        tree: Tree

    cyclic: list[typing.Any] = []
    cyclic.append(cyclic)
    with pytest.raises(Invalid):
        DataclassSchema(Forest)({"tree": cyclic})


def test_generic_recursive_type_alias() -> None:
    """A generic recursive alias substitutes its argument at every level."""

    @dataclass
    class Forest:
        tree: GenericTree[str]

    schema = DataclassSchema(Forest)
    assert schema({"tree": ["a", ["b"]]}).tree == ["a", ["b"]]
    with pytest.raises(MultipleInvalid):
        schema({"tree": ["a", [1]]})


def test_json_type_alias_in_a_typeddict() -> None:
    """The classic recursive JSON alias validates arbitrary JSON in a TypedDict."""

    class Document(TypedDict):
        body: Json

    schema = TypedDictSchema(Document)
    body = {"a": [1, 2.5, None, {"b": True}]}
    assert schema({"body": body}) == {"body": body}
    with pytest.raises(MultipleInvalid):
        schema({"body": {"a": [object()]}})


def test_type_alias_that_only_refers_to_itself_is_refused() -> None:
    """``type Loop = Loop`` names no type at all, so the schema is refused."""

    @dataclass
    class Endless:
        value: Loop

    with pytest.raises(SchemaError, match="only refers to itself"):
        DataclassSchema(Endless)


def test_type_alias_with_an_unresolvable_value_is_refused() -> None:
    """An alias whose value names an undefined type raises SchemaError, not NameError."""

    @dataclass
    class Broken:
        value: Unresolved

    with pytest.raises(SchemaError, match="its value does not resolve"):
        DataclassSchema(Broken)


def test_type_alias_of_a_dataclass_list_constructs_instances() -> None:
    """An alias hiding a dataclass still builds instances, validated or trusted."""

    @dataclass
    class Family:
        kids: Kids
        groups: list[Kids] = field(default_factory=list)

    schema = DataclassSchema(Family)
    data = {"kids": [{"name": "a"}], "groups": [[{"name": "b"}]]}
    expected = Family(kids=[Child("a")], groups=[[Child("b")]])
    assert schema(data) == expected
    assert schema.construct(data) == expected


def test_type_alias_in_a_decorator() -> None:
    """The decorator unwraps an alias on a parameter and on the return."""

    @probatio(returns=True)
    def double(value: Positive) -> Positive:
        return value * 2

    assert double(2) == 4
    with pytest.raises(MultipleInvalid):
        double(0)
    with pytest.raises(MultipleInvalid):
        double(-1)


# TypeVars


def test_bound_typevar_validates_as_its_bound() -> None:
    """A TypeVar with a bound validates as the bound."""

    @dataclass
    class Box:
        value: Bounded  # type: ignore[valid-type]
        values: list[Bounded] = field(default_factory=list)  # type: ignore[valid-type]

    assert DataclassSchema(Box)({"value": 1, "values": [2]}).values == [2]
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Box)({"value": "x"})
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Box)({"value": 1, "values": ["x"]})


def test_constrained_typevar_validates_as_any_constraint() -> None:
    """A TypeVar constrained to int and str accepts either and nothing else."""

    @dataclass
    class Box:
        value: Constrained  # type: ignore[valid-type]

    schema = DataclassSchema(Box)
    assert schema({"value": 1}).value == 1
    assert schema({"value": "a"}).value == "a"
    with pytest.raises(MultipleInvalid):
        schema({"value": 1.5})


def test_free_typevar_accepts_anything() -> None:
    """A TypeVar with no bound and no constraints accepts any value, on purpose."""

    class Box(TypedDict):
        value: Free  # type: ignore[valid-type]

    assert TypedDictSchema(Box)({"value": object}) == {"value": object}


def test_typevar_in_a_typeddict() -> None:
    """A bound TypeVar field in a TypedDict validates as its bound."""

    class Box(TypedDict):
        value: Bounded  # type: ignore[valid-type]

    with pytest.raises(MultipleInvalid):
        TypedDictSchema(Box)({"value": "x"})


def test_typevar_in_a_decorator() -> None:
    """A decorated function's TypeVar parameter validates as its bound."""

    @probatio
    def echo(value: Bounded) -> Bounded:
        return value

    assert echo(3) == 3
    with pytest.raises(MultipleInvalid):
        echo("x")


def test_typevar_with_a_forward_reference_bound_is_refused() -> None:
    """A string bound that is never resolved is refused at construction."""

    @dataclass
    class Box:
        value: ForwardBound  # type: ignore[valid-type]

    with pytest.raises(SchemaError, match="forward reference"):
        DataclassSchema(Box)


def test_typevar_with_a_lazy_bound_that_does_not_resolve_is_refused() -> None:
    """A PEP 695 bound naming an undefined type raises SchemaError, not NameError."""

    @dataclass
    class Box:
        value: LazyBound  # type: ignore[valid-type]

    with pytest.raises(SchemaError, match="its bound does not resolve"):
        DataclassSchema(Box)


# Final


def test_final_field_validates_as_its_type() -> None:
    """A Final[int] field with a default is still a constructor field, validated."""

    @dataclass
    class Config:
        port: Final[int] = 80  # type: ignore[misc]

    assert DataclassSchema(Config)({}).port == 80
    assert DataclassSchema(Config)({"port": 8080}).port == 8080
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Config)({"port": "x"})


def test_final_wrapping_a_container() -> None:
    """Final[list[int]] validates the list's elements."""

    @dataclass
    class Config:
        ports: Final[list[int]]  # type: ignore[misc]

    assert DataclassSchema(Config)({"ports": [1]}).ports == [1]
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Config)({"ports": ["x"]})


def test_final_keeps_the_key_spec_inside_it() -> None:
    """A Key inside Final[Annotated[...]] still renames the field."""

    @dataclass
    class Config:
        port: Final[Annotated[int, Key(alias="p")]] = 80  # type: ignore[misc]

    assert DataclassSchema(Config)({"p": 1}).port == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Config)({"p": "x"})


def test_annotated_final_validates_as_its_type() -> None:
    """Annotated[Final[int], ...] unwraps the Final inside the Annotated."""

    @dataclass
    class Config:
        port: Annotated[Final[int], "doc"]  # type: ignore[misc]

    with pytest.raises(MultipleInvalid):
        DataclassSchema(Config)({"port": "x"})


def test_bare_final_is_refused() -> None:
    """A bare Final carries no type, so the schema names the fix."""

    @dataclass
    class Config:
        port: Final = 80  # type: ignore[misc]

    with pytest.raises(SchemaError, match=r"like Final\[int\]"):
        DataclassSchema(Config)


# ReadOnly


@needs_read_only
def test_read_only_validates_as_its_type() -> None:
    """A ReadOnly[int] TypedDict field validates as int."""

    class Record(TypedDict):
        value: ReadOnly[int]

    assert TypedDictSchema(Record)({"value": 1}) == {"value": 1}
    with pytest.raises(MultipleInvalid):
        TypedDictSchema(Record)({"value": "x"})
    with pytest.raises(MultipleInvalid):
        TypedDictSchema(Record)({})


@needs_read_only
@pytest.mark.parametrize("order", ["outer", "inner"])
def test_read_only_combines_with_not_required_in_either_order(order: str) -> None:
    """ReadOnly[NotRequired[int]] and NotRequired[ReadOnly[int]] are both optional."""
    if order == "outer":

        class Record(TypedDict):
            value: ReadOnly[NotRequired[int]]

    else:

        class Record(TypedDict):  # type: ignore[no-redef]
            value: NotRequired[ReadOnly[int]]

    schema = TypedDictSchema(Record)
    assert schema({}) == {}
    assert schema({"value": 1}) == {"value": 1}
    with pytest.raises(MultipleInvalid):
        schema({"value": "x"})


@needs_read_only
def test_read_only_required_in_a_non_total_typeddict() -> None:
    """Required[ReadOnly[int]] stays required in a total=False TypedDict."""

    class Record(TypedDict, total=False):
        value: Required[ReadOnly[int]]

    with pytest.raises(MultipleInvalid):
        TypedDictSchema(Record)({})


@needs_read_only
def test_read_only_keeps_annotated_metadata_in_order() -> None:
    """Metadata inside and outside the qualifiers runs inner first, then outer."""

    class Record(TypedDict):
        value: Annotated[
            ReadOnly[Annotated[NotRequired[int], Coerce(int)]], Range(min=1)
        ]

    schema = TypedDictSchema(Record)
    assert schema({"value": "5"}) == {"value": 5}
    assert schema({}) == {}
    with pytest.raises(MultipleInvalid):
        schema({"value": "0"})


@needs_read_only
def test_read_only_keeps_the_key_spec() -> None:
    """A Key outside ReadOnly[NotRequired[...]] still renames the field."""

    class Record(TypedDict):
        value: Annotated[ReadOnly[NotRequired[int]], Key(alias="v")]

    schema = TypedDictSchema(Record)
    assert schema({"v": 1}) == {"value": 1}
    assert schema({}) == {}


@needs_read_only
def test_type_is_return_validates_as_bool() -> None:
    """A TypeIs return annotation validates the result as a bool."""

    @probatio(returns=True)
    def is_text(value: object) -> TypeIs[str]:
        return value  # type: ignore[return-value]

    assert is_text(True) is True
    with pytest.raises(Invalid):
        is_text("yes")


# Other unwrapped forms


def test_type_guard_return_validates_as_bool() -> None:
    """A TypeGuard return annotation validates the result as a bool."""

    @probatio(returns=True)
    def is_text(value: object) -> TypeGuard[str]:
        return value  # type: ignore[return-value]

    assert is_text(False) is False
    with pytest.raises(Invalid):
        is_text("yes")


def test_literal_string_validates_as_str() -> None:
    """LiteralString is a str at runtime, so it validates as one."""

    @dataclass
    class Query:
        sql: LiteralString

    assert DataclassSchema(Query)({"sql": "select 1"}).sql == "select 1"
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Query)({"sql": 1})


def test_bare_containers_keep_their_isinstance_check() -> None:
    """A bare deque or Iterable has no element type, so it still checks the type."""

    @dataclass
    class Bare:
        queue: deque  # type: ignore[type-arg]
        source: Iterable  # type: ignore[type-arg]

    queue = deque([1])
    assert DataclassSchema(Bare)({"queue": queue, "source": []}).queue is queue
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Bare)({"queue": [1], "source": 5})


# Refusals


@pytest.mark.parametrize(
    ("annotation", "match"),
    [
        (Iterable[int], r"Annotate it as list\[int\] instead"),
        (Iterator[str], r"Annotate it as list\[str\] instead"),
        (Collection[int], r"Annotate it as list\[int\] instead"),
        (deque[int], r"Annotate it as list\[int\] instead"),
        (defaultdict[str, int], r"Annotate it as dict\[str, int\] instead"),
        (OrderedDict[str, int], r"Annotate it as dict\[str, int\] instead"),
        (ChainMap[str, int], r"Annotate it as dict\[str, int\] instead"),
        (Counter[str], r"Annotate it as dict\[str, int\] instead"),
        (type[int], r"a class is not checked against type\[...\]"),
        (Self, "there is no class here to resolve it against"),
        (Never, "no value satisfies it"),
        (Point, "a NamedTuple's fields are not checked"),
        (list[ClassVar[int]], "it does not describe a value"),
        (Params, "it does not describe a value"),
        (Range(min=0), "is not a type"),
        (5, "is not a type"),
    ],
    ids=repr,
)
def test_annotation_that_validates_nothing_is_refused(
    annotation: typing.Any, match: str
) -> None:
    """A form that would validate nothing raises SchemaError naming field and form."""
    holder = dataclass(type("Holder", (), {"__annotations__": {"value": annotation}}))

    with pytest.raises(SchemaError, match="field 'value' of 'Holder': ") as caught:
        DataclassSchema(holder)
    assert caught.match(match)


def test_refusal_names_the_innermost_field() -> None:
    """A refusal inside a nested dataclass names the nested field, not the outer one."""

    @dataclass
    class Outer:
        inner: Inner

    with pytest.raises(SchemaError, match="field 'items' of 'Inner': "):
        DataclassSchema(Outer)


def test_refusal_nested_in_a_container() -> None:
    """A refused form inside list[...] is refused too, naming the inner piece."""

    @dataclass
    class Holder:
        queues: list[deque[int]]

    with pytest.raises(SchemaError, match=r"collections.deque\[int\] cannot be"):
        DataclassSchema(Holder)


def test_refusal_in_a_typeddict() -> None:
    """A TypedDict field of a refused form names the field and the TypedDict."""

    class Record(TypedDict):
        value: Self  # type: ignore[misc]

    with pytest.raises(SchemaError, match=r"field 'value' of 'Record': typing\.Self"):
        TypedDictSchema(Record)


def test_refusal_in_a_decorator_parameter() -> None:
    """A refused parameter annotation fails when the decorator is applied."""

    def consume(items: Iterable[int]) -> list[int]:
        return list(items)

    with pytest.raises(SchemaError, match="parameter 'items' of 'consume': "):
        probatio(consume)


def test_refusal_of_a_typing_form_is_not_called_a_validator() -> None:
    """typing.Self is callable, but the decorator does not call it a validator."""

    def method(other: Self) -> Self:  # type: ignore[misc]
        return other

    with pytest.raises(SchemaError, match="there is no class here") as caught:
        probatio(method)
    assert "annotated with a validator" not in str(caught.value)


def test_refusal_in_a_decorator_return_only_when_validated() -> None:
    """A refused return annotation only matters when the return is validated."""

    def numbers() -> Iterator[int]:
        return iter([1])

    assert list(probatio(numbers)()) == [1]
    with pytest.raises(SchemaError, match="the return of 'numbers': "):
        probatio(returns=True)(numbers)
