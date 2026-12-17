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
import types
import typing
from collections import ChainMap, Counter, OrderedDict, defaultdict, deque
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
)
from dataclasses import InitVar, asdict, dataclass, field
from typing import (
    Annotated,
    ClassVar,
    Final,
    Generic,
    Literal,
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
    Length,
    MultipleInvalid,
    Range,
    SchemaError,
    TypedDictSchema,
    probatio,
)
from probatio.dataclass_schema import _build_discriminant
from probatio.humanize import humanize_error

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
type Nest[T] = T | list[Nest[list[T]]]
type Port = Annotated[int, Key(alias="p")]
type PortAgain = Port
type Renamed[T] = Annotated[T, Key(alias="v")]
type Wrapped = Annotated[Wrapped, str.strip]
type Password = Annotated[str, Key(secret=True)]
type AdminFlag = Annotated[bool, Key(forbidden=True)]
type Trimmed = Annotated[str, str.strip]
type TrimmedTree = Annotated[list[TrimmedTree] | str, Length(min=1)]
type Primary = Literal["red", "blue"]
type Color = Literal[Primary, "green"]
type Echo = Literal[Echo, "a"]
type NotALiteral = int
type Palette = Primary
type Both = Literal["a", "b"]
type CircleTag = Literal["circle"]
type Nested = list[Nested]
type SelfWrappedLiteral = Annotated[SelfWrappedLiteral, "doc"]
type NodeList = list[TreeNode]
type AliasedRoutedA = RoutedA
type ChildAlias = Child
type Broken = DoesNotExist  # type: ignore[name-defined]  # noqa: F821
type Grow[T] = Literal[Grow[list[T]], "a"]
type Empty = Literal[Empty]
type IntRecord = GenericRecord[int]
type IntBox = GenericBox[int]
type BareBox = GenericBox
type BareRecord = GenericRecord
type BoundedList[T: int] = list[T]
type BoundedTree[T: int] = list[BoundedTree[T]] | T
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


class ChildRecord(TypedDict):
    """A nested TypedDict, for the alias differential."""

    name: str


@dataclass
class Circle:
    """A tagged union member."""

    kind: Literal["circle"]
    radius: int


@dataclass
class Square:
    """The other tagged union member."""

    kind: Literal["square"]
    side: int


@dataclass
class AliasedCircle:
    """A tagged union member whose tag is spelled through an alias."""

    kind: CircleTag
    radius: int


@dataclass
class EitherLetter:
    """A union member whose tag field allows two values, through an alias."""

    kind: Literal[Both]


@dataclass
class InlineEitherLetter:
    """The same member with its two tag values written inline."""

    kind: Literal["a", "b"]


@dataclass
class LetterA:
    """A union member tagged ``"a"`` only, told apart by its extra field."""

    kind: Literal["a"]
    note: str = "only a"


@dataclass
class TreeNode:
    """A dataclass that recurses through a type alias of a list of itself."""

    name: str
    children: NodeList = field(default_factory=list)


@dataclass
class RoutedA:
    """A tagged member reachable from a "b" tag through a coercer."""

    kind: Literal["a"]
    radius: int


@dataclass
class RoutedB:
    """The member the raw "b" tag names."""

    kind: Literal["b"]


def _rewrite_tag(value: typing.Any) -> typing.Any:
    """Turn a "b" tag into an "a" tag, leaving anything else alone."""
    if isinstance(value, dict) and value.get("kind") == "b":
        return {**value, "kind": "a"}
    return value


@dataclass
class TaggedWithCache:
    """A tagged member with an ``init=False`` field typed by a broken alias."""

    kind: Literal["x"]
    cache: Broken = field(init=False, default=None)


class GenericRecord[T](TypedDict):
    """A generic TypedDict, validated with its argument filled in."""

    value: T


@dataclass
class GenericBox[T]:
    """A generic dataclass, built with its argument filled in."""

    item: T


@dataclass
class GenericNode[T]:
    """A recursive generic dataclass: its children are nodes of the same ``T``."""

    value: T
    children: list[GenericNode[T]] = field(default_factory=list)


@dataclass
class QuotedIntBox(GenericBox["int"]):
    """Inherits ``GenericBox`` with its argument written as a string."""


@dataclass
class QuotedListBox[U](GenericBox["list[U]"]):
    """A quoted base argument naming the subclass's own parameter."""


@dataclass
class GrowingBox[T]:
    """A generic dataclass whose recursion wraps its argument one level further."""

    deeper: GrowingBox[list[T]] | None = None


class Pingable(typing.Protocol):
    """A Protocol that is not runtime checkable, so class checks raise."""

    def ping(self) -> None:
        """Answer a ping."""


class Point(NamedTuple):
    """A NamedTuple, which a schema refuses as a field type."""

    x: int
    y: int


class GenericPoint(NamedTuple, Generic[Free]):  # noqa: UP046 - the spelling under test
    """A generic NamedTuple in the ``Generic[T]`` spelling."""

    x: Free  # type: ignore[valid-type]


class NewGenericPoint[T](NamedTuple):
    """A generic NamedTuple in the PEP 695 spelling."""

    x: T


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


def test_generic_type_alias_missing_an_argument_is_refused() -> None:
    """Swapped[int] leaves ``V`` of ``type Swapped[K, V]`` without a value, so it is refused."""

    @dataclass
    class Mapping:
        value: Swapped[int]  # type: ignore[type-arg]

    with pytest.raises(SchemaError, match="do not match the alias's type parameters"):
        DataclassSchema(Mapping)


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

    with pytest.raises(SchemaError, match="'DoesNotExist' is not defined"):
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


_NO_DEFAULT = object()


def _holder(annotation: typing.Any, default: typing.Any = _NO_DEFAULT) -> type:
    """Build a dataclass with one field ``value``, annotated with a live object."""
    namespace: dict[str, typing.Any] = {"__annotations__": {"value": annotation}}
    if default is not _NO_DEFAULT:
        namespace["value"] = default
    return dataclass(type("Holder", (), namespace))


def test_alias_uses_are_keyed_by_identity_not_repr() -> None:
    """Two distinct aliases sharing a name and repr are never mistaken for each other."""

    def make_inner() -> typing.Any:
        type Alias[T] = T
        return Alias

    inner = make_inner()

    def make_outer() -> typing.Any:
        type Alias[T] = list[inner[T]]  # type: ignore[valid-type]
        return Alias

    outer = make_outer()
    schema = DataclassSchema(_holder(outer[Annotated[int, []]]))
    assert schema({"value": [1]}).value == [1]
    with pytest.raises(MultipleInvalid):
        schema({"value": [[]]})


@pytest.mark.parametrize(
    "argument", [int, Annotated[int, []]], ids=["hashable", "unhashable"]
)
def test_alias_that_grows_its_argument_is_refused(argument: typing.Any) -> None:
    """An alias whose recursion never repeats its arguments is refused, not overflowed."""
    with pytest.raises(SchemaError, match="field 'value' of 'Holder': ") as caught:
        DataclassSchema(_holder(Nest[argument]))
    assert caught.match("expands without end")


def test_generic_recursive_alias_with_an_unhashable_argument() -> None:
    """A recursive alias over an unhashable argument still meets itself and builds."""
    schema = DataclassSchema(_holder(GenericTree[Annotated[str, []]]))
    assert schema({"value": ["a", ["b"]]}).value == ["a", ["b"]]
    with pytest.raises(MultipleInvalid):
        schema({"value": ["a", [1]]})


def test_key_inside_a_type_alias_applies_to_the_field() -> None:
    """A Key in the alias's Annotated metadata renames the dataclass field."""

    @dataclass
    class Server:
        port: Port

    assert DataclassSchema(Server)({"p": 1}).port == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Server)({"p": "x"})


def test_key_inside_an_alias_of_an_alias() -> None:
    """A Key two aliases away still applies."""

    @dataclass
    class Server:
        port: PortAgain

    assert DataclassSchema(Server)({"p": 1}).port == 1


def test_key_inside_a_generic_alias() -> None:
    """A Key in a generic alias applies once its argument is filled in."""

    @dataclass
    class Box:
        value: Renamed[int]

    assert DataclassSchema(Box)({"v": 1}).value == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Box)({"v": "x"})


def test_key_inside_an_alias_under_final() -> None:
    """Final[Port] keeps the alias's Key."""

    @dataclass
    class Server:
        port: Final[Port] = 80  # type: ignore[misc]

    assert DataclassSchema(Server)({"p": 1}).port == 1
    assert DataclassSchema(Server)({}).port == 80


def test_key_inside_an_alias_with_outer_metadata() -> None:
    """An outer Annotated around the alias adds its validators to the alias's Key."""

    @dataclass
    class Server:
        port: Annotated[Port, Range(min=1)]

    assert DataclassSchema(Server)({"p": 1}).port == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Server)({"p": 0})


def test_secret_key_inside_an_alias_redacts_the_value() -> None:
    """A Key(secret=True) in an alias keeps the value out of error messages."""

    @dataclass
    class Login:
        password: Password

    data = {"password": 123}
    with pytest.raises(MultipleInvalid) as caught:
        DataclassSchema(Login)(data)
    assert "<redacted>" in humanize_error(data, caught.value)
    assert "123" not in humanize_error(data, caught.value)


def test_forbidden_key_inside_an_alias_rejects_the_field() -> None:
    """A Key(forbidden=True) in an alias rejects a supplied value, else the default."""

    @dataclass
    class Account:
        is_admin: AdminFlag = False

    schema = DataclassSchema(Account)
    assert schema({}).is_admin is False
    with pytest.raises(MultipleInvalid):
        schema({"is_admin": True})


def test_key_in_an_alias_and_outside_it_is_two_keys() -> None:
    """A Key on the alias and another around it is refused, like any two Keys."""

    @dataclass
    class Server:
        port: Annotated[Port, Key(alias="q")]

    with pytest.raises(SchemaError, match="more than one Key spec"):
        DataclassSchema(Server)


def test_key_inside_an_alias_in_a_typeddict() -> None:
    """NotRequired[Port] in a TypedDict keeps the alias's Key and stays optional."""

    class Server(TypedDict):
        port: NotRequired[Port]

    assert TypedDictSchema(Server)({"p": 1}) == {"port": 1}
    assert TypedDictSchema(Server)({}) == {}


@needs_read_only
def test_key_inside_an_alias_under_read_only() -> None:
    """ReadOnly[Port] in a TypedDict keeps the alias's Key."""

    class Server(TypedDict):
        port: ReadOnly[Port]

    assert TypedDictSchema(Server)({"p": 1}) == {"port": 1}


def test_alias_that_wraps_itself_in_metadata_is_refused() -> None:
    """``type W = Annotated[W, f]`` has no type under its metadata, so it is refused."""

    @dataclass
    class Text:
        value: Wrapped

    with pytest.raises(SchemaError, match=r"field 'value' of 'Text': .*only refers to"):
        DataclassSchema(Text)


def _outcome(schema: typing.Any, data: typing.Any) -> typing.Any:
    """Return what validating ``data`` gives: the fields, or the error and its text."""
    try:
        return ("ok", asdict(schema(data)))
    except Invalid as exc:
        return (type(exc).__name__, str(exc), humanize_error(data, exc))


def _assert_same_as_inline(
    aliased: typing.Any, inline: typing.Any, inputs: list[typing.Any]
) -> None:
    """Assert an annotation behaves exactly like the same annotation written inline."""
    aliased_schema = DataclassSchema(_holder(aliased))
    inline_schema = DataclassSchema(_holder(inline))
    for data in inputs:
        assert _outcome(aliased_schema, data) == _outcome(inline_schema, data), data


def test_key_under_final_inside_annotated() -> None:
    """A secret Key under Final inside Annotated still redacts the rejected value."""
    annotation = Annotated[Final[Annotated[str, Key(secret=True)]], "doc"]
    schema = DataclassSchema(_holder(annotation))

    data = {"value": 123}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    assert "<redacted>" in humanize_error(data, caught.value)
    assert "123" not in humanize_error(data, caught.value)
    _assert_same_as_inline(
        annotation,
        Annotated[str, Key(secret=True), "doc"],
        [{"value": "x"}, {"value": 123}],
    )


@pytest.mark.parametrize(
    ("annotation", "inline"),
    [
        (
            Annotated[Final[Annotated[int, Key(alias="v")]], "doc"],
            Annotated[int, Key(alias="v")],
        ),
        (Annotated[Final[Port], "doc"], Annotated[int, Key(alias="p")]),
    ],
    ids=["inline-key", "alias-key"],
)
def test_alias_key_under_final_inside_annotated(
    annotation: typing.Any, inline: typing.Any
) -> None:
    """An alias Key behind Final inside Annotated renames the field like inline."""
    _assert_same_as_inline(
        annotation,
        inline,
        [{"v": 1}, {"p": 1}, {"v": "x"}, {"p": "x"}, {"value": 1}, {}],
    )


def test_forbidden_key_under_final_inside_annotated() -> None:
    """A forbidden Key under Final inside Annotated still rejects a supplied value."""

    @dataclass
    class Account:
        is_admin: Annotated[Final[AdminFlag], "doc"] = False  # type: ignore[misc]

    assert DataclassSchema(Account)({}).is_admin is False
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Account)({"is_admin": True})


def test_literal_with_an_alias_member() -> None:
    """``Literal[Primary, "green"]`` accepts the alias's values, not the alias."""
    schema = DataclassSchema(_holder(Color))
    assert schema({"value": "red"}).value == "red"
    assert schema({"value": "green"}).value == "green"
    with pytest.raises(MultipleInvalid):
        schema({"value": Primary})
    _assert_same_as_inline(
        Color,
        Literal["red", "blue", "green"],
        [{"value": "red"}, {"value": "blue"}, {"value": "green"}, {"value": "x"}],
    )


def test_literal_alias_that_refers_to_itself_ends() -> None:
    """A Literal alias listing itself contributes its other values once, then stops."""
    _assert_same_as_inline(Echo, Literal["a"], [{"value": "a"}, {"value": "b"}])


def test_literal_member_alias_of_a_non_literal_is_refused() -> None:
    """A Literal member alias that names a plain type is refused."""
    with pytest.raises(SchemaError, match="must name a Literal"):
        DataclassSchema(_holder(Literal[NotALiteral, "a"]))


def test_annotated_around_an_annotated_alias() -> None:
    """Metadata around an Annotated alias joins it, keeping the final type check."""
    annotation = Annotated[Trimmed, len]
    schema = DataclassSchema(_holder(annotation))
    with pytest.raises(MultipleInvalid):
        schema({"value": " x "})
    _assert_same_as_inline(
        annotation,
        Annotated[str, str.strip, len],
        [{"value": " x "}, {"value": "x"}, {"value": ""}],
    )


def test_annotated_alias_metadata_runs_before_outer_coercers() -> None:
    """An alias's own metadata runs before a coercer wrapped around it."""
    annotation = Annotated[Annotated[Trimmed, Coerce(str)], Length(min=1)]
    _assert_same_as_inline(
        annotation,
        Annotated[str, str.strip, Coerce(str), Length(min=1)],
        [{"value": " x "}, {"value": "  "}, {"value": "x"}],
    )


def test_annotated_around_a_recursive_annotated_alias() -> None:
    """A recursive alias with its own metadata, wrapped in more, still builds."""
    schema = DataclassSchema(_holder(Annotated[TrimmedTree, Length(max=2)]))
    assert schema({"value": ["a", ["b"]]}).value == ["a", ["b"]]
    for bad in (["a", "b", "c"], ["a", [""]], []):
        with pytest.raises(MultipleInvalid):
            schema({"value": bad})


def _alias_chain(annotation: typing.Any, length: int) -> typing.Any:
    """Wrap ``annotation`` in a chain of ``length`` distinct type aliases."""
    for index in range(length):
        annotation = typing.TypeAliasType(f"Link{index}", annotation)
    return annotation


_WRAPPINGS: dict[str, Callable[[typing.Any], typing.Any]] = {
    "one alias": lambda annotation: _alias_chain(annotation, 1),
    "nine aliases": lambda annotation: _alias_chain(annotation, 9),
    "generic alias": lambda annotation: Identity[annotation],
}

# (annotation, holder kind, field default, inputs). Each input is validated through
# the inline annotation and through every wrapping; a passing dataclass input is
# also fed to construct().
_DIFFERENTIAL_FORMS: dict[str, tuple[typing.Any, str, typing.Any, list[typing.Any]]] = {
    "literal": (
        Literal["a", "b"],
        "dataclass",
        _NO_DEFAULT,
        [{"value": "a"}, {"value": "c"}, {}],
    ),
    "key secret": (
        Annotated[str, Key(secret=True)],
        "dataclass",
        _NO_DEFAULT,
        [{"value": "x"}, {"value": 123}],
    ),
    "key alias": (
        Annotated[int, Key(alias="v")],
        "dataclass",
        _NO_DEFAULT,
        [{"v": 1}, {"v": "x"}, {"value": 1}],
    ),
    "key forbidden": (
        Annotated[bool, Key(forbidden=True)],
        "dataclass",
        False,
        [{}, {"value": True}],
    ),
    "nested dataclass": (
        Child,
        "dataclass",
        _NO_DEFAULT,
        [{"value": {"name": "a"}}, {"value": {"name": 1}}, {"value": 1}],
    ),
    "nested typeddict": (
        ChildRecord,
        "dataclass",
        _NO_DEFAULT,
        [{"value": {"name": "a"}}, {"value": {"name": 1}}],
    ),
    "tagged union": (
        Circle | Square,
        "dataclass",
        _NO_DEFAULT,
        [
            {"value": {"kind": "circle", "radius": 1}},
            {"value": {"kind": "square", "side": "x"}},
            {"value": {"kind": "other"}},
        ],
    ),
    "final": (Final[int], "dataclass", _NO_DEFAULT, [{"value": 1}, {"value": "x"}]),
    "not required": (
        NotRequired[int],
        "typeddict",
        _NO_DEFAULT,
        [{}, {"value": 1}, {"value": "x"}],
    ),
    "not required key": (
        NotRequired[Annotated[int, Key(alias="v")]],
        "typeddict",
        _NO_DEFAULT,
        [{}, {"v": 1}, {"v": "x"}, {"value": 1}],
    ),
}
if sys.version_info >= (3, 13):
    _DIFFERENTIAL_FORMS["read only"] = (
        ReadOnly[NotRequired[int]],
        "typeddict",
        _NO_DEFAULT,
        [{}, {"value": 1}, {"value": "x"}],
    )


def _schema_for(annotation: typing.Any, kind: str, default: typing.Any) -> typing.Any:
    """Build the schema for a one-field holder of ``annotation``."""
    if kind == "typeddict":
        return TypedDictSchema(TypedDict("Record", {"value": annotation}))  # type: ignore[operator]
    return DataclassSchema(_holder(annotation, default))


def _full_outcome(schema: typing.Any, data: typing.Any) -> typing.Any:
    """Return the validated result (fields for a dataclass), or the error and texts."""
    try:
        result = schema(data)
    except Invalid as exc:
        return (type(exc).__name__, str(exc), humanize_error(data, exc))
    return ("ok", result if isinstance(result, dict) else vars(result))


@pytest.mark.parametrize("wrapping", list(_WRAPPINGS))
@pytest.mark.parametrize("form", list(_DIFFERENTIAL_FORMS))
def test_aliased_annotation_behaves_like_inline(form: str, wrapping: str) -> None:
    """An annotation behind an alias, a chain of nine, or a generic alias acts inline."""
    annotation, kind, default, inputs = _DIFFERENTIAL_FORMS[form]
    inline = _schema_for(annotation, kind, default)
    aliased = _schema_for(_WRAPPINGS[wrapping](annotation), kind, default)

    for data in inputs:
        expected = _full_outcome(inline, data)
        assert _full_outcome(aliased, data) == expected, data
        if kind == "dataclass" and expected[0] == "ok":
            assert vars(aliased.construct(data)) == vars(inline.construct(data))


def test_secret_key_at_the_end_of_a_nine_alias_chain() -> None:
    """A secret Key nine distinct aliases deep is found, so the value stays redacted."""
    schema = DataclassSchema(_holder(_alias_chain(Annotated[str, Key(secret=True)], 9)))

    data = {"value": 123}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    assert "<redacted>" in humanize_error(data, caught.value)
    assert "123" not in humanize_error(data, caught.value)


def test_literal_member_through_an_alias_chain() -> None:
    """``Literal[Palette, "green"]`` with ``type Palette = Primary`` takes all three."""
    _assert_same_as_inline(
        Literal[Palette, "green"],
        Literal["red", "blue", "green"],
        [{"value": "red"}, {"value": "blue"}, {"value": "green"}, {"value": "x"}],
    )


def test_literal_member_alias_with_metadata_is_refused() -> None:
    """A Literal member alias that resolves to an Annotated Literal is refused."""
    annotated = typing.TypeAliasType("Annotated", Annotated[Literal["a"], "doc"])
    with pytest.raises(SchemaError, match="must name a Literal"):
        DataclassSchema(_holder(Literal[annotated, "b"]))


def test_union_tag_through_an_alias_still_discriminates() -> None:
    """A tag spelled ``type CircleTag = Literal["circle"]`` routes like the inline tag."""
    _assert_same_as_inline(
        AliasedCircle | Square,
        Circle | Square,
        [
            {"value": {"kind": "circle", "radius": 1}},
            {"value": {"kind": "circle", "radius": "x"}},
            {"value": {"kind": "square", "side": "x"}},
            {"value": {"kind": "other"}},
        ],
    )


def test_union_tag_alias_with_two_values_is_not_one_tag() -> None:
    """``Literal[Both]`` holds two values, so "a" is not routed to the "a"-only member."""
    _assert_same_as_inline(
        EitherLetter | LetterA,
        InlineEitherLetter | LetterA,
        [
            {"value": {"kind": "a"}},
            {"value": {"kind": "b"}},
            {"value": {"kind": "c"}},
        ],
    )


def test_literal_member_alias_that_wraps_itself_is_refused() -> None:
    """A Literal member alias that only wraps itself in metadata is refused."""
    with pytest.raises(SchemaError, match="only refers to itself"):
        DataclassSchema(_holder(Literal[SelfWrappedLiteral, "a"]))


def test_construct_through_a_recursive_alias_of_plain_lists() -> None:
    """construct() passes a recursive alias of plain lists through, like validating."""
    schema = DataclassSchema(_holder(Nested))
    data = {"value": [[], [[]]]}
    assert schema.construct(data).value == schema(data).value


def test_construct_through_an_alias_recursing_via_a_dataclass() -> None:
    """construct() through ``type NodeList = list[TreeNode]`` builds the whole tree."""
    schema = DataclassSchema(_holder(NodeList))
    data = {"value": [{"name": "a", "children": [{"name": "b"}]}]}
    expected = [TreeNode("a", [TreeNode("b")])]
    assert schema.construct(data).value == expected
    assert schema(data).value == expected


def test_construct_with_a_typevar_field_validates() -> None:
    """construct() of a bound TypeVar field falls back to validating, same result."""

    @dataclass
    class Box:
        value: Bounded  # type: ignore[valid-type]

    assert DataclassSchema(Box).construct({"value": 1}).value == 1


def test_annotated_union_member_keeps_its_coercer_before_routing() -> None:
    """An Annotated member is tried in order, so its coercer can rewrite the tag."""
    schema = DataclassSchema(
        _holder(Annotated[RoutedA, Coerce(_rewrite_tag)] | RoutedB)
    )
    assert schema({"value": {"kind": "b", "radius": 1}}).value == RoutedA("a", 1)


def test_alias_union_member_still_routes_by_tag() -> None:
    """A plain alias member still gets the tag discriminator; an Annotated one not."""
    assert _build_discriminant([AliasedRoutedA, RoutedB], [object, object])
    assert (
        _build_discriminant(
            [Annotated[RoutedA, Coerce(_rewrite_tag)], RoutedB], [object, object]
        )
        is None
    )


@pytest.mark.parametrize(
    "annotation",
    [
        Annotated[Child, "doc"] | object,
        Child | object,
        Child | typing.Any,
        Child | Annotated[dict[str, int], "doc"],
    ],
    ids=["annotated", "plain", "any", "annotated-dict"],
)
def test_construct_does_not_dispatch_a_dict_another_member_accepts(
    annotation: typing.Any,
) -> None:
    """A dict ``object`` accepts is not fed to the dataclass constructor."""
    schema = DataclassSchema(_holder(annotation))
    data = {"value": {"x": 1}}
    assert schema.construct(data).value == schema(data).value == {"x": 1}


@pytest.mark.parametrize(
    ("aliased", "inline"),
    [(BareBox, GenericBox), (BareRecord, GenericRecord)],
    ids=["dataclass", "typeddict"],
)
def test_alias_of_a_bare_generic_class_acts_inline(
    aliased: typing.Any, inline: typing.Any
) -> None:
    """``type BareBox = GenericBox`` routes like ``GenericBox`` written inline."""
    _assert_same_as_inline(
        aliased, inline, [{"value": {"item": 1}}, {"value": {"value": 1}}, {"value": 1}]
    )


def test_construct_fast_path_through_a_plain_alias() -> None:
    """A plain alias of a dataclass keeps the generated fast constructor."""
    schema = DataclassSchema(_holder(ChildAlias | int))
    assert schema._fast_constructor() is not None
    assert schema.construct({"value": {"name": "a"}}).value == Child("a")
    assert schema.construct({"value": 5}).value == 5


def test_construct_fast_path_beside_a_literal() -> None:
    """A Literal alternative never holds a dict, so the fast constructor is kept."""
    schema = DataclassSchema(_holder(Child | Literal["none"]))
    assert schema._fast_constructor() is not None
    assert schema.construct({"value": "none"}).value == "none"
    assert schema.construct({"value": {"name": "a"}}).value == Child("a")


def test_construct_beside_a_protocol_falls_back() -> None:
    """A Protocol that cannot answer class checks counts as maybe holding a dict."""
    schema = DataclassSchema(_holder(Child | Pingable))
    assert schema._fast_constructor() is None
    assert schema.construct({"value": {"name": "a"}}).value == Child("a")


def test_union_tags_ignore_fields_outside_the_constructor() -> None:
    """An init=False field with a broken alias does not break tag detection."""
    schema = DataclassSchema(_holder(TaggedWithCache | RoutedB))
    assert schema({"value": {"kind": "x"}}).value.kind == "x"
    assert schema({"value": {"kind": "b"}}).value == RoutedB("b")


def test_alias_chain_past_the_depth_cap_is_refused() -> None:
    """1,200 distinct aliases around int are refused with a SchemaError, not a crash."""
    with pytest.raises(SchemaError, match="field 'value' of 'Holder': ") as caught:
        DataclassSchema(_holder(_alias_chain(int, 1200)))
    assert caught.match("nests more than 64 type aliases deep")


def test_alias_chain_within_the_depth_cap_resolves() -> None:
    """A long but finite chain of distinct aliases still resolves."""
    _assert_same_as_inline(
        _alias_chain(Annotated[int, Key(alias="v")], 60),
        Annotated[int, Key(alias="v")],
        [{"v": 1}, {"v": "x"}],
    )


def test_literal_alias_growing_through_its_members_is_refused() -> None:
    """``type Grow[T] = Literal[Grow[list[T]], "a"]`` is refused, not overflowed."""
    with pytest.raises(SchemaError, match="expands without end"):
        DataclassSchema(_holder(Grow[int]))


def test_literal_alias_with_no_values_is_refused() -> None:
    """``type Empty = Literal[Empty]`` has no values, so it is refused."""
    with pytest.raises(SchemaError, match="has no values"):
        DataclassSchema(_holder(Empty))


class _IntRecord(TypedDict):
    """``GenericRecord[int]`` written out by hand."""

    value: int


@dataclass
class _IntBox:
    """``GenericBox[int]`` written out by hand."""

    item: int


def test_sequence_matches_a_homogeneous_tuple() -> None:
    """``Sequence[int]`` behaves exactly like ``tuple[int, ...]``: a list or a tuple."""
    _assert_same_as_inline(
        typing.Sequence[int],
        tuple[int, ...],
        [{"value": [1]}, {"value": (1,)}, {"value": (1, "x")}, {"value": "1"}],
    )


@pytest.mark.parametrize(
    "annotation", [GenericRecord[int], IntRecord], ids=["inline", "alias"]
)
def test_generic_typeddict_validates_its_argument(annotation: typing.Any) -> None:
    """``GenericRecord[int]`` validates like the TypedDict written with ``int``."""
    _assert_same_as_inline(
        annotation,
        _IntRecord,
        [{"value": {"value": 1}}, {"value": {"value": "x"}}, {"value": {}}],
    )


def test_bare_generic_typeddict_leaves_its_parameter_unbound() -> None:
    """A bare ``GenericRecord`` accepts any value, as an unbound ``T`` does."""
    schema = DataclassSchema(_holder(GenericRecord))
    assert schema({"value": {"value": object}}).value == {"value": object}


def test_generic_typeddict_at_the_top_level() -> None:
    """``TypedDictSchema(GenericRecord[int])`` validates with ``int`` filled in."""
    schema = TypedDictSchema(GenericRecord[int])
    assert schema({"value": 1}) == {"value": 1}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": "x"})
    assert caught.value.errors[0].path == ["value"]


def test_generic_typeddict_in_the_generic_spelling() -> None:
    """A ``TypedDict, Generic[T]`` class binds T, and a bare subclass leaves it free."""

    class Record(TypedDict, Generic[Free]):
        value: Free  # type: ignore[valid-type]

    class RecordChild(Record):  # type: ignore[type-arg]
        label: str

    assert TypedDictSchema(Record[str])({"value": "a"}) == {"value": "a"}
    with pytest.raises(MultipleInvalid):
        TypedDictSchema(Record[str])({"value": 1})
    assert TypedDictSchema(RecordChild)({"value": 1, "label": "y"}) == {
        "value": 1,
        "label": "y",
    }


def test_generic_typeddict_qualifiers_take_the_argument() -> None:
    """``NotRequired[list[T]]`` in a generic TypedDict is ``NotRequired[list[int]]``."""

    class Page[T](TypedDict):
        items: NotRequired[list[T]]

    schema = TypedDictSchema(Page[int])
    assert schema({}) == {}
    assert schema({"items": [1]}) == {"items": [1]}
    with pytest.raises(MultipleInvalid):
        schema({"items": ["x"]})


@pytest.mark.parametrize(
    "annotation", [GenericBox[int], IntBox], ids=["inline", "alias"]
)
def test_generic_dataclass_builds_from_a_dict(annotation: typing.Any) -> None:
    """``GenericBox[int]`` builds from a dict and checks ``item`` as an int."""
    schema = DataclassSchema(_holder(annotation))
    built = schema({"value": {"item": 1}}).value
    assert type(built) is GenericBox
    assert built.item == 1
    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": {"item": "x"}})
    assert caught.value.errors[0].path == ["value", "item"]


def test_generic_dataclass_matches_the_hand_written_one() -> None:
    """``GenericBox[int]`` fails exactly where the hand-written ``_IntBox`` does."""
    inputs = [{"item": 1}, {"item": "x"}, {}, {"item": 1, "extra": 2}, "box"]
    generic = DataclassSchema(GenericBox[int])
    written = DataclassSchema(_IntBox)
    for data in inputs:
        try:
            outcome: typing.Any = ("ok", asdict(generic(data)))
        except Invalid as exc:
            outcome = (str(exc), humanize_error(data, exc))
        try:
            expected: typing.Any = ("ok", asdict(written(data)))
        except Invalid as exc:
            expected = (str(exc), humanize_error(data, exc))
        assert outcome == expected, data


def test_generic_dataclass_passes_an_instance_through() -> None:
    """An existing ``GenericBox`` is accepted as is, the way a bare one is."""
    box = GenericBox("anything")
    assert DataclassSchema(_holder(GenericBox[int]))({"value": box}).value is box


def test_generic_dataclass_with_nested_arguments() -> None:
    """``GenericBox[list[GenericBox[int]]]`` checks all the way down."""
    schema = DataclassSchema(_holder(GenericBox[list[GenericBox[int]]]))
    assert schema({"value": {"item": [{"item": 1}]}}).value.item[0].item == 1
    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": {"item": [{"item": "x"}]}})
    assert caught.value.errors[0].path == ["value", "item", 0, "item"]


def test_generic_dataclass_in_unions() -> None:
    """``GenericBox[int] | None`` and ``GenericBox[int] | str`` build the box too."""
    optional = DataclassSchema(_holder(GenericBox[int] | None))
    assert optional({"value": None}).value is None
    assert optional({"value": {"item": 1}}).value == GenericBox(1)

    either = DataclassSchema(_holder(GenericBox[int] | str))
    assert either({"value": "text"}).value == "text"
    assert either({"value": {"item": 1}}).value == GenericBox(1)
    with pytest.raises(MultipleInvalid):
        either({"value": {"item": "x"}})


def test_generic_dataclass_construct_builds_the_box() -> None:
    """``construct`` builds a ``GenericBox[int]`` field like the validating call."""
    cases = [
        (GenericBox[int], {"item": 1}),
        (GenericBox[int] | str, {"item": 1}),
        (list[GenericBox[int]], [{"item": 1}]),
    ]
    for annotation, value in cases:
        schema = DataclassSchema(_holder(annotation))
        built = schema.construct({"value": value})
        assert built == schema({"value": value}), annotation
        assert "GenericBox" in repr(built.value), annotation


def test_generic_dataclass_at_the_top_level() -> None:
    """``DataclassSchema(GenericBox[int])`` builds a ``GenericBox`` and compiles."""
    schema = DataclassSchema(GenericBox[int])
    assert schema({"item": 1}) == GenericBox(1)
    assert schema.construct({"item": 1}) == GenericBox(1)
    with pytest.raises(MultipleInvalid):
        schema({"item": "x"})


def test_generic_dataclass_through_a_generic_base() -> None:
    """``class Sub(Base[int])`` and ``class Sub[U](Base[list[U]])`` bind the base."""

    @dataclass
    class Base[T]:
        item: T

    @dataclass
    class Fixed(Base[int]):
        label: str = ""

    @dataclass
    class Lists[U](Base[list[U]]):
        pass

    with pytest.raises(MultipleInvalid):
        DataclassSchema(Fixed)({"item": "x"})
    assert DataclassSchema(Lists[str])({"item": ["a"]}).item == ["a"]
    with pytest.raises(MultipleInvalid) as caught:
        DataclassSchema(Lists[str])({"item": ["a", 1]})
    assert caught.value.errors[0].path == ["item", 1]


def test_generic_dataclass_field_redeclared_in_a_subclass() -> None:
    """A subclass's own annotation of a field wins over its generic base's."""

    @dataclass
    class Base[T]:
        item: T

    @dataclass
    class Narrowed(Base[int]):
        item: str  # type: ignore[assignment]

    assert DataclassSchema(Narrowed)({"item": "x"}).item == "x"


def test_generic_dataclass_field_from_two_bases_takes_the_first() -> None:
    """A field both generic bases declare takes the bindings of the first in the MRO."""

    @dataclass
    class Left[T]:
        item: T

    @dataclass
    class Right[U]:
        item: U

    @dataclass
    class Both(Left[int], Right[str]):
        pass

    assert DataclassSchema(Both)({"item": 1}) == Both(1)
    with pytest.raises(MultipleInvalid, match="expected int"):
        DataclassSchema(Both)({"item": "x"})


def test_generic_dataclass_initvar_takes_the_argument() -> None:
    """An ``InitVar[T]`` field is checked against the argument too."""

    @dataclass
    class Seeded[T]:
        seed: InitVar[T]
        total: int = 0

        def __post_init__(self, seed: T) -> None:
            self.total = 1

    assert DataclassSchema(Seeded[int])({"seed": 1}).total == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(Seeded[int])({"seed": "x"})


def test_recursive_generic_dataclass() -> None:
    """``Node[int]`` with ``children: list[Node[T]]`` refers back to itself."""
    schema = DataclassSchema(_holder(GenericNode[int]))
    built = schema({"value": {"value": 1, "children": [{"value": 2}]}}).value
    assert built.children[0].value == 2
    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": {"value": 1, "children": [{"value": "x"}]}})
    assert caught.value.errors[0].path == ["value", "children", 0, "value"]
    assert DataclassSchema(GenericNode)({"value": "any", "children": [{"value": 1}]})


def test_generic_dataclass_that_grows_its_argument_is_refused() -> None:
    """A class whose recursion wraps its own argument further is refused, not looped."""
    with pytest.raises(SchemaError, match="generic class expands without end"):
        DataclassSchema(_holder(GrowingBox[int]))


def test_generic_dataclass_with_a_type_var_tuple_is_refused() -> None:
    """A class over ``*Ts`` cannot pair its arguments with parameters, so it is refused."""

    @dataclass
    class Row[*Ts]:
        size: int

    with pytest.raises(SchemaError, match="do not match the class's type parameters"):
        DataclassSchema(_holder(Row[int, str]))


def test_generic_dataclass_discriminated_union() -> None:
    """A tagged union with a generic member still routes on the tag."""

    @dataclass
    class Plain:
        kind: Literal["plain"]

    @dataclass
    class Boxed[T]:
        kind: Literal["boxed"]
        item: T

    schema = DataclassSchema(_holder(Plain | Boxed[int]))
    assert schema({"value": {"kind": "boxed", "item": 1}}).value == Boxed("boxed", 1)
    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": {"kind": "boxed", "item": "x"}})
    assert caught.value.errors[0].path == ["value", "item"]


def test_generic_typeddict_inside_a_generic_dataclass() -> None:
    """``Holder[int]`` fills ``int`` into its ``GenericRecord[T]`` field."""

    @dataclass
    class Holder[U]:
        record: GenericRecord[U]

    schema = DataclassSchema(Holder[int])
    assert schema({"record": {"value": 1}}).record == {"value": 1}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"record": {"value": "x"}})
    assert caught.value.errors[0].path == ["record", "value"]


def test_quoted_argument_to_a_generic_class_is_resolved() -> None:
    """``Box["int"]`` and ``GenericRecord["int"]`` check for an int, as written bare."""
    assert DataclassSchema(GenericBox["int"])({"item": 1}) == GenericBox(1)
    with pytest.raises(MultipleInvalid, match="expected int"):
        DataclassSchema(GenericBox["int"])({"item": "x"})
    with pytest.raises(MultipleInvalid, match="expected int"):
        TypedDictSchema(GenericRecord["int"])({"value": "x"})


def test_quote_nested_in_an_argument_is_resolved() -> None:
    """``Box[list["int"]]`` checks for a list of ints, the quote resolved in place."""
    schema = DataclassSchema(GenericBox[list["int"]])
    assert schema({"item": [1]}) == GenericBox([1])
    with pytest.raises(MultipleInvalid, match="expected int"):
        schema({"item": ["x"]})


def test_quoted_argument_in_a_generic_base_is_resolved() -> None:
    """A quoted base argument resolves in the subclass, its own parameters included."""
    assert DataclassSchema(QuotedIntBox)({"item": 1}) == QuotedIntBox(1)
    with pytest.raises(MultipleInvalid, match="expected int"):
        DataclassSchema(QuotedIntBox)({"item": "x"})
    assert DataclassSchema(QuotedListBox[int])({"item": [1]}).item == [1]
    with pytest.raises(MultipleInvalid):
        DataclassSchema(QuotedListBox[int])({"item": ["x"]})


def test_quoted_argument_that_does_not_resolve_is_refused() -> None:
    """A quoted argument naming nothing is still a SchemaError for the field."""
    with pytest.raises(SchemaError, match="field 'item' of 'GenericBox'"):
        DataclassSchema(GenericBox["NoSuchType"])


def test_deep_diamond_of_generic_bases_is_walked_once() -> None:
    """A long chain of diamonds over a generic base still binds its parameter."""
    top: typing.Any = QuotedIntBox
    for level in range(60):
        left = dataclass(type(f"Left{level}", (top,), {}))
        right = dataclass(type(f"Right{level}", (top,), {}))
        top = dataclass(type(f"Join{level}", (left, right), {}))

    assert DataclassSchema(top)({"item": 1}).item == 1
    with pytest.raises(MultipleInvalid, match="expected int at 'item'"):
        DataclassSchema(top)({"item": "x"})


@needs_read_only
def test_bare_use_inside_a_self_applied_build_takes_the_default() -> None:
    """A bare ``Node`` field means ``Node[int]``, even inside a ``Node[T]`` build."""
    param = TypeVar("param", default=int)  # type: ignore[call-arg]
    node: typing.Any = types.new_class("Node", (Generic[param],))
    node.__annotations__ = {"item": param, "child": node | None}
    node.child = None
    node = dataclass(node)

    schema = DataclassSchema(node[param])
    assert schema({"item": "x", "child": {"item": 1}}).child.item == 1
    with pytest.raises(MultipleInvalid, match=r"expected int at 'child\.item'"):
        schema({"item": "x", "child": {"item": "x"}})


@needs_read_only
def test_bare_generic_dataclass_takes_its_parameter_default() -> None:
    """A bare generic dataclass whose ``T`` defaults to ``int`` checks for an int."""
    param = TypeVar("param", default=int)  # type: ignore[call-arg]
    defaulted: typing.Any = dataclass(
        types.new_class(
            "Defaulted",
            (Generic[param],),
            exec_body=lambda namespace: namespace.update(
                {"__annotations__": {"item": param}}
            ),
        )
    )
    assert DataclassSchema(defaulted)({"item": 1}).item == 1
    with pytest.raises(MultipleInvalid):
        DataclassSchema(defaulted)({"item": "x"})
    assert DataclassSchema(defaulted[str])({"item": "x"}).item == "x"


def test_alias_of_a_generic_dataclass_matches_inline() -> None:
    """An alias of ``GenericBox[int]`` behaves exactly like the inline annotation."""
    _assert_same_as_inline(
        IntBox,
        GenericBox[int],
        [{"value": GenericBox(1)}, {"value": {"item": 1}}, {"value": 1}],
    )


def test_bare_generic_alias_keeps_its_bound() -> None:
    """A bare generic alias leaves its parameter unbound, but the bound applies."""
    _assert_same_as_inline(BoundedList, list[int], [{"value": [1]}, {"value": ["x"]}])


def test_bare_recursive_generic_alias_keeps_its_bound() -> None:
    """A bare ``type Tree[T: int] = list[Tree[T]] | T`` validates nested ints."""
    schema = DataclassSchema(_holder(BoundedTree))
    assert schema({"value": [1, [2]]}).value == [1, [2]]
    with pytest.raises(MultipleInvalid):
        schema({"value": ["x"]})


@needs_read_only
def test_bare_generic_alias_takes_its_parameter_default() -> None:
    """``type Values[T = int] = list[T]`` used bare validates as list[int]."""
    param = TypeVar("param", default=int)  # type: ignore[call-arg]
    values = typing.TypeAliasType("Values", list[param], type_params=(param,))  # type: ignore[valid-type]
    schema = DataclassSchema(_holder(values))
    assert schema({"value": [1]}).value == [1]
    with pytest.raises(MultipleInvalid):
        schema({"value": ["x"]})
    _assert_same_as_inline(values, list[int], [{"value": [1]}, {"value": ["x"]}])


@needs_read_only
def test_partially_applied_alias_takes_the_remaining_defaults() -> None:
    """``type Pair[K, V = int] = dict[K, V]`` used as Pair[str] is dict[str, int]."""
    key = TypeVar("key")
    value = TypeVar("value", default=int)  # type: ignore[call-arg]
    pair = typing.TypeAliasType("Pair", dict[key, value], type_params=(key, value))  # type: ignore[valid-type]
    _assert_same_as_inline(
        pair[str],
        dict[str, int],
        [{"value": {"a": 1}}, {"value": {"a": "x"}}, {"value": {1: 1}}],
    )


@needs_read_only
def test_parameter_default_may_name_an_earlier_parameter() -> None:
    """``type Pair[T = int, U = T]`` is tuple[int, int] bare, tuple[str, str] as Pair[str]."""
    first = TypeVar("first", default=int)  # type: ignore[call-arg]
    second = TypeVar("second", default=first)  # type: ignore[call-arg]
    pair = typing.TypeAliasType(
        "Pair",
        tuple[first, second],  # type: ignore[valid-type]
        type_params=(first, second),
    )
    inputs = [{"value": (1, 1)}, {"value": (1, "x")}, {"value": ("a", "b")}]
    _assert_same_as_inline(pair, tuple[int, int], inputs)
    _assert_same_as_inline(pair[str], tuple[str, str], inputs)


@needs_read_only
def test_parameter_default_that_does_not_resolve_is_refused() -> None:
    """A lazy PEP 696 default naming an undefined type raises SchemaError, not NameError."""
    namespace: dict[str, typing.Any] = {}
    # The default syntax needs Python 3.13 to even parse, so it cannot live at
    # module level next to the other aliases.
    exec("type Values[T = Missing] = list[T]", namespace)  # noqa: S102

    with pytest.raises(SchemaError, match="'Missing' is not defined"):
        DataclassSchema(_holder(namespace["Values"]))


@needs_read_only
def test_class_parameter_default_that_does_not_resolve_is_refused() -> None:
    """A generic dataclass whose lazy default is undefined raises SchemaError."""
    namespace: dict[str, typing.Any] = {"dataclass": dataclass}
    # Like the alias above: the default syntax needs Python 3.13 to parse.
    exec("@dataclass\nclass Box[T = Missing]:\n    item: T", namespace)  # noqa: S102

    with pytest.raises(SchemaError, match="'Missing' is not defined"):
        DataclassSchema(_holder(namespace["Box"]))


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


@pytest.mark.parametrize(
    "annotation",
    [GenericPoint[int], NewGenericPoint[int]],
    ids=["Generic", "PEP 695"],
)
def test_generic_named_tuple_is_refused(annotation: typing.Any) -> None:
    """A generic NamedTuple is refused like a bare one, not passed as isinstance."""
    with pytest.raises(SchemaError, match="field 'value' of 'Holder': ") as caught:
        DataclassSchema(_holder(annotation))
    assert caught.match("a NamedTuple's fields are not checked")


def test_generic_named_tuple_is_refused_in_a_typeddict() -> None:
    """A generic NamedTuple TypedDict field is refused, naming the field."""

    class Record(TypedDict):
        value: GenericPoint[int]

    with pytest.raises(SchemaError, match="field 'value' of 'Record': "):
        TypedDictSchema(Record)


def test_generic_named_tuple_is_refused_in_a_decorator() -> None:
    """A generic NamedTuple parameter is refused when the decorator is applied."""

    def move(point: NewGenericPoint[int]) -> NewGenericPoint[int]:
        return point

    with pytest.raises(SchemaError, match="parameter 'point' of 'move': "):
        probatio(move)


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
