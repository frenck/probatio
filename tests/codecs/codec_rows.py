"""The rows of the codec completeness matrix: one schema per public building block.

``ROWS`` maps a name to the shapes it is rendered in. The name is a public name
from ``probatio.__all__``, or a ``kind:detail`` tag for a shape that is not a
public name (a plain type, a literal, a mapping or sequence form). Each shape is
a ``(label, build)`` pair: the label reads like the schema and becomes part of the
row id, ``build()`` returns the schema itself.

``BATTERY`` is the set of JSON-shaped values every row is probed with. A new value
belongs here when a row needs a witness the battery does not have yet; every row
sees every value, so expect a few expectation changes when one is added.
"""

# Every builder is a lambda, even where the bare name would do (``lambda: Email()``,
# ``lambda: {}``): one uniform shape reads better across 300 rows than a mix.
# ruff: noqa: PLW0108, PIE807

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import math
import re
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict

from probatio import (
    ALLOW_EXTRA,
    ASCII,
    E164,
    IBAN,
    PASSTHROUGH,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    ULID,
    UUID,
    Abs,
    Alias,
    All,
    AllOrNone,
    Alpha,
    Alphanumeric,
    And,
    AsDate,
    AsDatetime,
    AsTime,
    AsTimedelta,
    AsTimezone,
    AtLeastOne,
    AtMostOne,
    Base64,
    Boolean,
    Byte,
    ByteLength,
    Capitalize,
    Check,
    Clamp,
    Coerce,
    CollapseWhitespace,
    Contains,
    CreditCard,
    DataclassSchema,
    DataURI,
    Date,
    Datetime,
    Dedupe,
    DefaultTo,
    Divide,
    Duration,
    Email,
    EmptyToNone,
    EndsWith,
    EnsureList,
    Equal,
    ExactlyOne,
    ExactSequence,
    Exclusive,
    Extra,
    First,
    Forbidden,
    Fqdn,
    FqdnUrl,
    FromEpoch,
    FromJSONString,
    FromPercentage,
    Hex,
    HexColor,
    HexInt,
    Hostname,
    Immutable,
    In,
    Inclusive,
    Invalid,
    IPAddress,
    IPNetwork,
    IPv4Address,
    IPv6Address,
    IsBlockDevice,
    IsDir,
    IsFalse,
    IsFifo,
    IsFile,
    IsRegex,
    IsSocket,
    IsSymlink,
    IsTrue,
    Join,
    JSONString,
    Key,
    Last,
    Latitude,
    Length,
    Literal,
    Longitude,
    Lower,
    MacAddress,
    Map,
    Marker,
    Match,
    Maybe,
    Modulo,
    Msg,
    MultipleOf,
    Multiply,
    Negative,
    NonEmpty,
    NonNegative,
    NormalizeMacAddress,
    NotIn,
    NoWhitespace,
    Number,
    Object,
    Offset,
    Optional,
    Or,
    PathExists,
    Percentage,
    Port,
    Positive,
    PrintableASCII,
    Range,
    Remap,
    Remove,
    RemovePrefix,
    RemoveSuffix,
    Replace,
    Required,
    RequiredIf,
    RequiredWith,
    RequiredWithout,
    Round,
    RoundDown,
    RoundUp,
    Scale,
    Schema,
    Secret,
    Self,
    Set,
    SetTo,
    Slug,
    SmallFloat,
    Snap,
    SomeOf,
    Sort,
    Sorted,
    Split,
    StartsWith,
    Strip,
    Switch,
    TaggedUnion,
    Time,
    TimeZone,
    TimeZoneInfo,
    Title,
    Truncate,
    TypedDictSchema,
    Union,
    Unique,
    Unordered,
    Upper,
    Url,
    Without,
    WriteOnce,
    create_dataclass_schema,
    create_typeddict_schema,
    extra,
    message,
    truth,
)
from probatio import Any as AnyOf

if TYPE_CHECKING:
    from collections.abc import Callable


class Color(enum.Enum):
    """A plain enum."""

    RED = "red"
    GREEN = "green"


class Level(enum.IntEnum):
    """An enum whose members are integers."""

    LOW = 1
    HIGH = 2


class Mode(enum.StrEnum):
    """An enum whose members are strings."""

    AUTO = "auto"
    MANUAL = "manual"


@dataclasses.dataclass
class Point:
    """A dataclass with a required field and two defaults."""

    x: int
    y: int = 0
    label: str | None = None


@dataclasses.dataclass
class Line:
    """A dataclass that nests another one."""

    start: Point
    tags: list[str] = dataclasses.field(default_factory=list)


class Movie(TypedDict):
    """A TypedDict with an optional key."""

    title: str
    year: NotRequired[int]


@dataclasses.dataclass
class Account:
    """A dataclass whose fields carry validators and key options in ``Annotated``."""

    name: Annotated[str, Length(min=1)]
    password: Annotated[str, Key(secret=True)]


class Thing:
    """A class probatio knows nothing about."""

    def __init__(self) -> None:
        """Give the instance one attribute, for ``Object`` to read."""
        self.a = 1


def typed_callable(value: int) -> int:
    """Return the value; the parameter hint is all an encoder has to go on."""
    return value


def untyped_callable(value):
    """Return the value; no hint, so an encoder knows nothing about it."""
    return value


def union_callable(value: int | str) -> Any:
    """Return the value; the hint is a union."""
    return value


def pick_by_type(
    value: object, alternatives: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Narrow a ``Union`` to the alternatives whose ``type`` matches the value's."""
    if not isinstance(value, dict):
        return alternatives

    return [
        alternative
        for alternative in alternatives
        if alternative["type"] == value.get("type")
    ]


class FormattedValidator:
    """A custom validator that names its JSON Schema ``format``."""

    __probatio_json_format__ = "email"

    # The ``Any`` hint matters: ``to_openapi`` reads a callable's parameter hint,
    # ``Any`` tells it nothing, so ``strict=True`` refuses this one. An ``object``
    # hint would render as an open schema instead.
    def __call__(self, value: Any) -> Any:
        """Accept a string with an ``@`` in it."""
        if not isinstance(value, str) or "@" not in value:
            msg = "not an email"
            raise Invalid(msg)

        return value


FORMATTED = FormattedValidator()


def described_port(value: Any) -> Any:
    """Accept a port number: a non-boolean integer from 1 to 65535."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        msg = "not a port"
        raise Invalid(msg)

    return value


# A plain function is opaque to every encoder; this one says what it validates to.
described_port.__probatio_encode_as__ = All(int, Range(min=1, max=65535))  # type: ignore[attr-defined]


ROWS: dict[str, list[tuple[str, Callable[[], object]]]] = {
    # Plain Python types and literals.
    "type:int": [("int", lambda: int)],
    "type:str": [("str", lambda: str)],
    "type:float": [("float", lambda: float)],
    "type:bool": [("bool", lambda: bool)],
    "type:None": [("None", lambda: None)],
    "type:NoneType": [("type(None)", lambda: type(None))],
    "type:dict": [("dict", lambda: dict)],
    "type:list": [("list", lambda: list)],
    "type:tuple": [("tuple", lambda: tuple)],
    "type:set": [("set", lambda: set)],
    "type:object": [("object", lambda: object)],
    "type:bytes": [("bytes", lambda: bytes)],
    "type:custom-class": [("Thing", lambda: Thing)],
    "type:list[int]": [("list[int]", lambda: list[int])],
    "type:dict[str,int]": [("dict[str, int]", lambda: dict[str, int])],
    "literal:str": [("'on'", lambda: "on")],
    "literal:int": [("5", lambda: 5)],
    "literal:float": [("1.5", lambda: 1.5)],
    "literal:bool": [("True", lambda: True)],
    "enum:Enum": [("Color", lambda: Color)],
    "enum:IntEnum": [("Level", lambda: Level)],
    "enum:StrEnum": [("Mode", lambda: Mode)],
    "callable:typed": [("fn(value: int)", lambda: typed_callable)],
    "callable:untyped": [("fn(value)", lambda: untyped_callable)],
    "callable:union-hint": [("fn(value: int|str)", lambda: union_callable)],
    "callable:lambda": [("lambda", lambda: lambda v: v)],
    "callable:str.strip": [("str.strip", lambda: str.strip)],
    # Structural: mappings.
    "map:bare-keys": [("{'a': int, 'b': str}", lambda: {"a": int, "b": str})],
    "map:Required": [("{Required('a'): int}", lambda: {Required("a"): int})],
    "map:Optional": [("{Optional('a'): int}", lambda: {Optional("a"): int})],
    "map:Required+default": [
        ("{Required('a', default=1): int}", lambda: {Required("a", default=1): int})
    ],
    "map:Optional+default": [
        ("{Optional('a', default=1): int}", lambda: {Optional("a", default=1): int})
    ],
    "map:description": [
        (
            "{Required('a', description='d'): int}",
            lambda: {Required("a", description="d"): int},
        )
    ],
    "map:required=True": [
        ("Schema({'a': int}, required=True)", lambda: Schema({"a": int}, required=True))
    ],
    "map:ALLOW_EXTRA": [
        (
            "Schema({'a': int}, extra=ALLOW_EXTRA)",
            lambda: Schema({"a": int}, extra=ALLOW_EXTRA),
        )
    ],
    "map:REMOVE_EXTRA": [
        (
            "Schema({'a': int}, extra=REMOVE_EXTRA)",
            lambda: Schema({"a": int}, extra=REMOVE_EXTRA),
        )
    ],
    "map:PREVENT_EXTRA": [
        (
            "Schema({'a': int}, extra=PREVENT_EXTRA)",
            lambda: Schema({"a": int}, extra=PREVENT_EXTRA),
        )
    ],
    "map:extra=callable": [
        (
            "Schema({'a': int}, extra=lambda key: PREVENT_EXTRA)",
            lambda: Schema({"a": int}, extra=lambda _key: PREVENT_EXTRA),
        )
    ],
    "map:empty": [("{}", lambda: {})],
    "map:{str: int}": [("{str: int}", lambda: {str: int})],
    "map:{int: str}": [("{int: str}", lambda: {int: str})],
    "map:{str: int}+named": [("{'a': str, str: int}", lambda: {"a": str, str: int})],
    "map:{In: int}": [("{In(['a','b']): int}", lambda: {In(["a", "b"]): int})],
    "map:{Match: int}": [("{Match('^x'): int}", lambda: {Match("^x"): int})],
    "map:{Coerce(int): str}": [("{Coerce(int): str}", lambda: {Coerce(int): str})],
    "map:non-str-literal-key": [("{1: str}", lambda: {1: str})],
    "map:nested": [("{'a': {'b': int}}", lambda: {"a": {"b": int}})],
    "map:nested+required=True": [
        (
            "Schema({'a': {'b': int}}, required=True)",
            lambda: Schema({"a": {"b": int}}, required=True),
        )
    ],
    "map:nested-Schema-extra": [
        (
            "{'a': Schema({'b': int}, extra=ALLOW_EXTRA)}",
            lambda: {"a": Schema({"b": int}, extra=ALLOW_EXTRA)},
        )
    ],
    "map:Any-key": [
        ("{Required(Any('a','b')): int}", lambda: {Required(AnyOf("a", "b")): int})
    ],
    "map:Optional(Any-key)": [
        ("{Optional(Any('a','b')): int}", lambda: {Optional(AnyOf("a", "b")): int})
    ],
    "map:Required(str)": [("{Required(str): int}", lambda: {Required(str): int})],
    # Structural: sequences.
    "seq:[int]": [("[int]", lambda: [int])],
    "seq:[int,str]": [("[int, str]", lambda: [int, str])],
    "seq:[]": [("[]", lambda: [])],
    "seq:(int,)": [("(int,)", lambda: (int,))],
    "seq:(int,str)": [("(int, str)", lambda: (int, str))],
    "seq:{int}": [("{int}", lambda: {int})],
    "seq:frozenset": [("frozenset({int})", lambda: frozenset({int}))],
    "seq:[{..}]": [("[{'a': int}]", lambda: [{"a": int}])],
    # A ``Remove`` element compiles under the default policy, whatever the
    # enclosing schema says, so the policy variants must render no narrower.
    "seq:Remove": [
        ("[Remove({'a': int}), str]", lambda: [Remove({"a": int}), str]),
        (
            "Schema([Remove({'a': int}), str], extra=ALLOW_EXTRA)",
            lambda: Schema([Remove({"a": int}), str], extra=ALLOW_EXTRA),
        ),
        (
            "Schema([Remove({'a': int})], required=True)",
            lambda: Schema([Remove({"a": int})], required=True),
        ),
    ],
    "seq:[literal]": [("['a', 'b']", lambda: ["a", "b"])],
    # Recursion.
    "Self": [
        (
            "{'value': int, Optional('children'): [Self]}",
            lambda: {"value": int, Optional("children"): [Self]},
        ),
        (
            "{'a': Schema({Optional('n'): [Self]})}  (Self in nested Schema)",
            lambda: {"a": Schema({Optional("n"): [Self]})},
        ),
    ],
    # Dataclass / TypedDict.
    "DataclassSchema": [
        ("DataclassSchema(Point)", lambda: DataclassSchema(Point)),
        ("DataclassSchema(Line)  (nested)", lambda: DataclassSchema(Line)),
        (
            "DataclassSchema(Account)  (Annotated, Key(secret))",
            lambda: DataclassSchema(Account),
        ),
    ],
    "create_dataclass_schema": [
        ("create_dataclass_schema(Point)", lambda: create_dataclass_schema(Point))
    ],
    "TypedDictSchema": [("TypedDictSchema(Movie)", lambda: TypedDictSchema(Movie))],
    "create_typeddict_schema": [
        ("create_typeddict_schema(Movie)", lambda: create_typeddict_schema(Movie))
    ],
    "Key": [("DataclassSchema(Account)", lambda: DataclassSchema(Account))],
    "Object": [
        ("Object({'a': int}, cls=Thing)", lambda: Object({"a": int}, cls=Thing))
    ],
    # Markers.
    "Required": [("{Required('a'): int}", lambda: {Required("a"): int})],
    "Optional": [("{Optional('a'): int}", lambda: {Optional("a"): int})],
    "Marker": [("{Marker('a'): int}", lambda: {Marker("a"): int})],
    "Remove": [
        ("{Remove('a'): int, 'b': int}", lambda: {Remove("a"): int, "b": int}),
        ("{Remove(str): int}", lambda: {Remove(str): int}),
    ],
    "Forbidden": [
        (
            "{Forbidden('a'): object, 'b': int}",
            lambda: {Forbidden("a"): object, "b": int},
        ),
        (
            "Schema({Forbidden('a'): object}, extra=ALLOW_EXTRA)",
            lambda: Schema({Forbidden("a"): object}, extra=ALLOW_EXTRA),
        ),
        ("{Forbidden(str): object}", lambda: {Forbidden(str): object}),
    ],
    "Alias": [
        ("{Alias('new', 'old'): int}", lambda: {Alias("new", "old"): int}),
        (
            "{Alias('new', 'old', required=True): int}",
            lambda: {Alias("new", "old", required=True): int},
        ),
        (
            "{Alias('new', 'old', accept_canonical=False): int}",
            lambda: {Alias("new", "old", accept_canonical=False): int},
        ),
    ],
    "Secret": [
        ("{Secret('password'): str}", lambda: {Secret("password"): str}),
        (
            "{Secret(Required('password')): str}",
            lambda: {Secret(Required("password")): str},
        ),
    ],
    "Exclusive": [
        (
            "{Exclusive('a','g'): int, Exclusive('b','g'): int}",
            lambda: {Exclusive("a", "g"): int, Exclusive("b", "g"): int},
        ),
    ],
    "Inclusive": [
        (
            "{Inclusive('lat','g'): float, Inclusive('lon','g'): float}",
            lambda: {Inclusive("lat", "g"): float, Inclusive("lon", "g"): float},
        ),
        (
            "{Inclusive('a','g', default=1): int, Inclusive('b','g'): int}",
            lambda: {Inclusive("a", "g", default=1): int, Inclusive("b", "g"): int},
        ),
    ],
    "Extra": [
        ("{'a': int, Extra: object}", lambda: {"a": int, Extra: object}),
        ("{'a': int, Extra: int}", lambda: {"a": int, Extra: int}),
    ],
    "extra": [("{'a': int, extra: object}", lambda: {"a": int, extra: object})],
    "ALLOW_EXTRA": [
        (
            "Schema({'a': int}, extra=ALLOW_EXTRA)",
            lambda: Schema({"a": int}, extra=ALLOW_EXTRA),
        )
    ],
    "REMOVE_EXTRA": [
        (
            "Schema({'a': int}, extra=REMOVE_EXTRA)",
            lambda: Schema({"a": int}, extra=REMOVE_EXTRA),
        )
    ],
    "PREVENT_EXTRA": [
        (
            "Schema({'a': int}, extra=PREVENT_EXTRA)",
            lambda: Schema({"a": int}, extra=PREVENT_EXTRA),
        )
    ],
    "Schema": [("Schema(Schema(int))", lambda: Schema(Schema(int)))],
    # Combinators.
    "All": [
        ("All(int, Range(min=0, max=10))", lambda: All(int, Range(min=0, max=10))),
        ("All(str, Length(min=1, max=3))", lambda: All(str, Length(min=1, max=3))),
        ("All([int], Length(min=1))", lambda: All([int], Length(min=1))),
        (
            "All(Any(int,str), Any(str,None))  (conflict)",
            lambda: All(AnyOf(int, str), AnyOf(str, None)),
        ),
        (
            "All(Coerce(int), Range(min=1, max=65535))",
            lambda: All(Coerce(int), Range(min=1, max=65535)),
        ),
        ("All(str, Lower, Length(max=5))", lambda: All(str, Lower, Length(max=5))),
        ("All(EnsureList(), [int])", lambda: All(EnsureList(), [int])),
        ("All()", lambda: All()),
        ("All(dict)", lambda: All(dict)),
        ("All(str, Coerce(int))", lambda: All(str, Coerce(int))),
        ("All(list, Coerce(dict))", lambda: All(list, Coerce(dict))),
    ],
    "And": [("And(int, Range(min=0))", lambda: And(int, Range(min=0)))],
    "Any": [
        ("Any(int, str)", lambda: AnyOf(int, str)),
        ("Any('a', 'b', 'c')", lambda: AnyOf("a", "b", "c")),
        ("Any(int, None)", lambda: AnyOf(int, None)),
        ("Any({'a': int}, {'b': str})", lambda: AnyOf({"a": int}, {"b": str})),
        ("Any()", lambda: AnyOf()),
    ],
    "Or": [("Or(int, str)", lambda: Or(int, str))],
    "Union": [
        ("Union(int, str)", lambda: Union(int, str)),
        (
            "Union({'type':'a','x':int}, {'type':'b','y':str}, discriminant=...)",
            lambda: Union(
                {"type": "a", "x": int},
                {"type": "b", "y": str},
                discriminant=pick_by_type,
            ),
        ),
    ],
    "Switch": [("Switch(int, str)", lambda: Switch(int, str))],
    "TaggedUnion": [
        (
            "TaggedUnion('type', {'a': {'type':'a','x':int}, 'b': {'type':'b','y':str}})",
            lambda: TaggedUnion(
                "type",
                {"a": {"type": "a", "x": int}, "b": {"type": "b", "y": str}},
            ),
        ),
    ],
    "SomeOf": [
        (
            "SomeOf([int, Range(min=0)], min_valid=1, max_valid=1)",
            lambda: SomeOf([int, Range(min=0)], min_valid=1, max_valid=1),
        ),
        ("SomeOf([int, str], min_valid=1)", lambda: SomeOf([int, str], min_valid=1)),
        (
            "SomeOf([int, Range(min=0)], min_valid=2, max_valid=2)",
            lambda: SomeOf([int, Range(min=0)], min_valid=2, max_valid=2),
        ),
        (
            "SomeOf([int, str, None], min_valid=1, max_valid=2)",
            lambda: SomeOf([int, str, None], min_valid=1, max_valid=2),
        ),
        # A branch that equates across types (``In([1])`` takes ``True``) under
        # exactly one: the document may not count one match where Python counts two.
        (
            "SomeOf([In([1]), bool], min_valid=1, max_valid=1)",
            lambda: SomeOf([In([1]), bool], min_valid=1, max_valid=1),
        ),
        (
            "SomeOf([Equal(True), int], min_valid=1, max_valid=1)",
            lambda: SomeOf([Equal(True), int], min_valid=1, max_valid=1),
        ),
        # Listing the twin itself keeps ``oneOf`` exact: ``true`` matches twice
        # in JSON too.
        (
            "SomeOf([In([1, True]), bool], min_valid=1, max_valid=1)",
            lambda: SomeOf([In([1, True]), bool], min_valid=1, max_valid=1),
        ),
        # OpenAPI 3.0's ``type: integer`` beside the enum turns ``2.0`` away.
        (
            "SomeOf([In([2]), float], min_valid=1, max_valid=1)",
            lambda: SomeOf([In([2]), float], min_valid=1, max_valid=1),
        ),
    ],
    "Maybe": [
        ("Maybe(int)", lambda: Maybe(int)),
        ("Maybe(In(['a','b']))", lambda: Maybe(In(["a", "b"]))),
    ],
    "Msg": [("Msg(int, 'bad')", lambda: Msg(int, "bad"))],
    # Comparison / equality.
    "In": [
        ("In(['a', 'b'])", lambda: In(["a", "b"])),
        ("In([1, 'x', None])", lambda: In([1, "x", None])),
        ("In({'a': 'Label A'})", lambda: In({"a": "Label A"})),
        ("In([b'raw'])", lambda: In([b"raw"])),
        ("In(Color)", lambda: In(Color)),
        ("In(['A', 'b'], fold_case=True)", lambda: In(["A", "b"], fold_case=True)),
        ("In([])", lambda: In([])),
    ],
    "NotIn": [
        ("NotIn(['a', 'b'])", lambda: NotIn(["a", "b"])),
        ("NotIn([1])", lambda: NotIn([1])),
        ("NotIn([True])", lambda: NotIn([True])),
        ("NotIn([[1]])", lambda: NotIn([[1]])),
        ("NotIn([Decimal(1)])", lambda: NotIn([Decimal(1)])),
    ],
    "Equal": [
        ("Equal(5)", lambda: Equal(5)),
        ("Equal([1, 2])", lambda: Equal([1, 2])),
        ("Equal(None)", lambda: Equal(None)),
    ],
    "Literal": [
        ("Literal('x')", lambda: Literal("x")),
        ("Literal(None)", lambda: Literal(None)),
    ],
    "Range": [
        ("Range(min=0, max=10)", lambda: Range(min=0, max=10)),
        (
            "Range(min=0, max=10, min_included=False, max_included=False)",
            lambda: Range(min=0, max=10, min_included=False, max_included=False),
        ),
        ("Range(min=0.5)", lambda: Range(min=0.5)),
    ],
    "Clamp": [
        ("Clamp(0, 10)", lambda: Clamp(0, 10)),
        ("All(int, Clamp(0, 10))", lambda: All(int, Clamp(0, 10))),
    ],
    "Length": [
        ("Length(min=1, max=3)", lambda: Length(min=1, max=3)),
        ("Length()", lambda: Length()),
    ],
    "NonEmpty": [
        ("NonEmpty()", lambda: NonEmpty()),
        ("All(str, NonEmpty())", lambda: All(str, NonEmpty())),
        ("All([int], NonEmpty())", lambda: All([int], NonEmpty())),
    ],
    "Contains": [("Contains(1)", lambda: Contains(1))],
    "MultipleOf": [("MultipleOf(3)", lambda: MultipleOf(3))],
    "Positive": [("Positive()", lambda: Positive())],
    "Negative": [("Negative()", lambda: Negative())],
    "NonNegative": [("NonNegative()", lambda: NonNegative())],
    "Byte": [("Byte()", lambda: Byte())],
    "SmallFloat": [("SmallFloat()", lambda: SmallFloat())],
    "Latitude": [("Latitude()", lambda: Latitude())],
    "Longitude": [("Longitude()", lambda: Longitude())],
    "Percentage": [("Percentage()", lambda: Percentage())],
    "FromPercentage": [("FromPercentage()", lambda: FromPercentage())],
    "Port": [("Port()", lambda: Port())],
    # Numeric transforms.
    "Abs": [("Abs()", lambda: Abs())],
    "Round": [("Round(1)", lambda: Round(1))],
    "RoundUp": [("RoundUp()", lambda: RoundUp())],
    "RoundDown": [("RoundDown()", lambda: RoundDown())],
    "Snap": [("Snap(0.5)", lambda: Snap(0.5))],
    "Scale": [("Scale(2)", lambda: Scale(2))],
    "Multiply": [("Multiply(2)", lambda: Multiply(2))],
    "Divide": [("Divide(2)", lambda: Divide(2))],
    "Offset": [("Offset(2)", lambda: Offset(2))],
    "Modulo": [("Modulo(5)", lambda: Modulo(5))],
    "Remap": [("Remap(0, 1, 0, 100)", lambda: Remap(0, 1, 0, 100))],
    # Coercion.
    "Coerce": [
        ("Coerce(int)", lambda: Coerce(int)),
        ("Coerce(float)", lambda: Coerce(float)),
        ("Coerce(str)", lambda: Coerce(str)),
        ("Coerce(bool)", lambda: Coerce(bool)),
        ("Coerce(Color)", lambda: Coerce(Color)),
        ("Coerce(lambda v: v)", lambda: Coerce(lambda v: v)),
    ],
    "Boolean": [("Boolean()", lambda: Boolean())],
    "Number": [("Number(precision=4, scale=2)", lambda: Number(precision=4, scale=2))],
    "DefaultTo": [("DefaultTo(5)", lambda: DefaultTo(5))],
    "SetTo": [("SetTo(5)", lambda: SetTo(5))],
    "EmptyToNone": [("EmptyToNone()", lambda: EmptyToNone())],
    "Map": [
        ("Map({'on': True, 'off': False})", lambda: Map({"on": True, "off": False}))
    ],
    "PASSTHROUGH": [
        (
            "Map({'on': True}, default=PASSTHROUGH)",
            lambda: Map({"on": True}, default=PASSTHROUGH),
        )
    ],
    "IsTrue": [("IsTrue()", lambda: IsTrue())],
    "IsFalse": [("IsFalse()", lambda: IsFalse())],
    "Check": [
        ("Check(lambda v: bool(v), 'bad')", lambda: Check(lambda v: bool(v), "bad"))
    ],
    # Strings.
    "Match": [
        ("Match('a')", lambda: Match("a")),
        ("Match('^a+$')", lambda: Match("^a+$")),
        (
            "Match(re.compile('a', re.I))  (flags)",
            lambda: Match(re.compile("a", re.IGNORECASE)),
        ),
        ("Match('(?P<n>a)')  (python-only)", lambda: Match("(?P<n>a)")),
        ("Match(b'a')  (bytes)", lambda: Match(b"a")),
        ("Match('a|b')", lambda: Match("a|b")),
        ("Match('^a|b')  (anchor on one alternative)", lambda: Match("^a|b")),
    ],
    "Replace": [("Replace('a', 'b')", lambda: Replace("a", "b"))],
    "Lower": [("Lower", lambda: Lower)],
    "Upper": [("Upper", lambda: Upper)],
    "Capitalize": [("Capitalize", lambda: Capitalize)],
    "Title": [("Title", lambda: Title)],
    "Strip": [("Strip", lambda: Strip)],
    "Email": [("Email()", lambda: Email()), ("Email  (uncalled)", lambda: Email)],
    "Url": [("Url()", lambda: Url()), ("Url  (uncalled)", lambda: Url)],
    "FqdnUrl": [
        ("FqdnUrl()", lambda: FqdnUrl()),
        ("FqdnUrl  (uncalled)", lambda: FqdnUrl),
    ],
    "ASCII": [("ASCII()", lambda: ASCII())],
    "PrintableASCII": [("PrintableASCII()", lambda: PrintableASCII())],
    "Alpha": [("Alpha()", lambda: Alpha())],
    "Alphanumeric": [("Alphanumeric()", lambda: Alphanumeric())],
    "NoWhitespace": [("NoWhitespace()", lambda: NoWhitespace())],
    "Slug": [("Slug()", lambda: Slug())],
    "StartsWith": [("StartsWith('a')", lambda: StartsWith("a"))],
    "EndsWith": [("EndsWith('a')", lambda: EndsWith("a"))],
    "ByteLength": [("ByteLength(min=1, max=3)", lambda: ByteLength(min=1, max=3))],
    "HexColor": [("HexColor()", lambda: HexColor())],
    "IsRegex": [("IsRegex()", lambda: IsRegex())],
    "CollapseWhitespace": [("CollapseWhitespace()", lambda: CollapseWhitespace())],
    "RemovePrefix": [("RemovePrefix('prefix-')", lambda: RemovePrefix("prefix-"))],
    "RemoveSuffix": [("RemoveSuffix('-suffix')", lambda: RemoveSuffix("-suffix"))],
    "Truncate": [("Truncate(5)", lambda: Truncate(5))],
    # Encoding / formats / identifiers / network.
    "Base64": [("Base64()", lambda: Base64())],
    "Hex": [("Hex()", lambda: Hex())],
    "HexInt": [("HexInt()", lambda: HexInt())],
    "JSONString": [
        ("JSONString()", lambda: JSONString()),
        ("JSONString({'a': int})", lambda: JSONString({"a": int})),
    ],
    "FromJSONString": [("FromJSONString()", lambda: FromJSONString())],
    "CreditCard": [("CreditCard()", lambda: CreditCard())],
    "IBAN": [("IBAN()", lambda: IBAN())],
    "E164": [("E164()", lambda: E164())],
    "DataURI": [("DataURI()", lambda: DataURI())],
    "UUID": [("UUID()", lambda: UUID()), ("UUID(version=4)", lambda: UUID(version=4))],
    "ULID": [("ULID()", lambda: ULID())],
    "MacAddress": [("MacAddress()", lambda: MacAddress())],
    "NormalizeMacAddress": [("NormalizeMacAddress()", lambda: NormalizeMacAddress())],
    "IPAddress": [("IPAddress()", lambda: IPAddress())],
    "IPv4Address": [("IPv4Address()", lambda: IPv4Address())],
    "IPv6Address": [("IPv6Address()", lambda: IPv6Address())],
    "IPNetwork": [("IPNetwork()", lambda: IPNetwork())],
    "Hostname": [("Hostname()", lambda: Hostname())],
    "Fqdn": [("Fqdn()", lambda: Fqdn())],
    # Temporal.
    "Datetime": [
        ("Datetime()", lambda: Datetime()),
        ("Datetime('%d/%m/%Y')", lambda: Datetime("%d/%m/%Y")),
    ],
    "Date": [("Date()", lambda: Date())],
    "Time": [("Time()", lambda: Time())],
    "AsDatetime": [("AsDatetime()", lambda: AsDatetime())],
    "AsDate": [("AsDate()", lambda: AsDate())],
    "AsTime": [("AsTime()", lambda: AsTime())],
    "Duration": [("Duration()", lambda: Duration())],
    "AsTimedelta": [("AsTimedelta()", lambda: AsTimedelta())],
    "TimeZone": [("TimeZone()", lambda: TimeZone())],
    "TimeZoneInfo": [("TimeZoneInfo()", lambda: TimeZoneInfo())],
    "AsTimezone": [("AsTimezone()", lambda: AsTimezone())],
    "FromEpoch": [("FromEpoch()", lambda: FromEpoch())],
    # Structural validators.
    "ExactSequence": [
        ("ExactSequence([int, str])", lambda: ExactSequence([int, str])),
        ("ExactSequence([])", lambda: ExactSequence([])),
    ],
    "Unordered": [("Unordered([int, str])", lambda: Unordered([int, str]))],
    "Unique": [
        ("Unique()", lambda: Unique()),
        ("All([int], Unique())", lambda: All([int], Unique())),
        ("All([str], Unique())", lambda: All([str], Unique())),
        ("All([str], All(Unique()))", lambda: All([str], All(Unique()))),
        # The items render as strings, but lowercasing makes ``"A"`` and ``"a"``
        # duplicates before ``Unique`` compares them.
        ("All([Lower], Unique())", lambda: All([Lower], Unique())),
    ],
    "EnsureList": [
        ("EnsureList()", lambda: EnsureList()),
        ("EnsureList(int)", lambda: EnsureList(int)),
        ("EnsureList({'a': int})", lambda: EnsureList({"a": int})),
        (
            "All(EnsureList(int), Length(min=1))",
            lambda: All(EnsureList(int), Length(min=1)),
        ),
    ],
    "Set": [("Set()", lambda: Set())],
    "Sort": [("Sort()", lambda: Sort())],
    "Sorted": [("Sorted()", lambda: Sorted())],
    "Dedupe": [("Dedupe()", lambda: Dedupe())],
    "First": [("First()", lambda: First())],
    "Last": [("Last()", lambda: Last())],
    "Split": [("Split(',')", lambda: Split(","))],
    "Join": [("Join(',')", lambda: Join(","))],
    "Without": [("Without(1)", lambda: Without(1))],
    # Key presence / conditional.
    "AtLeastOne": [
        (
            "All(AtLeastOne('a','b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(AtLeastOne("a", "b"), {Optional("a"): int, Optional("b"): int}),
        )
    ],
    "AtMostOne": [
        (
            "All(AtMostOne('a','b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(AtMostOne("a", "b"), {Optional("a"): int, Optional("b"): int}),
        )
    ],
    "ExactlyOne": [
        (
            "All(ExactlyOne('a','b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(ExactlyOne("a", "b"), {Optional("a"): int, Optional("b"): int}),
        )
    ],
    "AllOrNone": [
        (
            "All(AllOrNone('a','b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(AllOrNone("a", "b"), {Optional("a"): int, Optional("b"): int}),
        )
    ],
    "RequiredWith": [
        (
            "All(RequiredWith('a','b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(
                RequiredWith("a", "b"), {Optional("a"): int, Optional("b"): int}
            ),
        )
    ],
    "RequiredWithout": [
        (
            "All(RequiredWithout('a','b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(
                RequiredWithout("a", "b"), {Optional("a"): int, Optional("b"): int}
            ),
        )
    ],
    "RequiredIf": [
        (
            "All(RequiredIf({'a': 1}, 'b'), {Optional('a'): int, Optional('b'): int})",
            lambda: All(
                RequiredIf({"a": 1}, "b"), {Optional("a"): int, Optional("b"): int}
            ),
        )
    ],
    "Immutable": [("Immutable('a')", lambda: Immutable("a"))],
    "WriteOnce": [("WriteOnce('a')", lambda: WriteOnce("a"))],
    # Filesystem predicates.
    "IsFile": [("IsFile()", lambda: IsFile())],
    "IsDir": [("IsDir()", lambda: IsDir())],
    "PathExists": [("PathExists()", lambda: PathExists())],
    "IsSymlink": [("IsSymlink()", lambda: IsSymlink())],
    "IsSocket": [("IsSocket()", lambda: IsSocket())],
    "IsFifo": [("IsFifo()", lambda: IsFifo())],
    "IsBlockDevice": [("IsBlockDevice()", lambda: IsBlockDevice())],
    # Decorator-built validators.
    "truth": [("truth(lambda v: bool(v))", lambda: truth(lambda v: bool(v)))],
    "message": [("@message('bad') fn", lambda: message("bad")(lambda v: v)())],
    # Shapes past the one-row-per-name minimum, each pinning an edge an encoder
    # once got wrong or could get wrong.
    "In:unhashable-members": [("In([[1, 2], [3]])", lambda: In([[1, 2], [3]]))],
    "In:space": [("In(['a b'], space='_')", lambda: In(["a b"], space="_"))],
    "Equal:dict": [("Equal({'a': 1})", lambda: Equal({"a": 1}))],
    "Match:flags": [
        (
            "Match(re.compile('^a.b$', re.S))",
            lambda: Match(re.compile("^a.b$", re.DOTALL)),
        ),
        (
            "Match(re.compile('^a$', re.M))",
            lambda: Match(re.compile("^a$", re.MULTILINE)),
        ),
    ],
    "Match:dollar": [
        ("Match('^a$')  ($ matches before trailing newline)", lambda: Match("^a$"))
    ],
    # Python reads ``\d`` as any Unicode digit, ECMA-262 as ASCII: kept where
    # that only narrows, dropped where ECMA would read it wider. ``\S`` goes as
    # the whitespace Python excludes, spelled out.
    "Match:ecma-classes": [
        (r"Match(r'^\d+$')", lambda: Match(r"^\d+$")),
        (r"Match(r'^\D+$')", lambda: Match(r"^\D+$")),
        (r"Match(r'^[^\d]+$')  (negated class)", lambda: Match(r"^[^\d]+$")),
        (r"Match(r'^\S+')  (spelled out)", lambda: Match(r"^\S+")),
        (
            r"Match(re.compile(r'^\d+', re.A))",
            lambda: Match(re.compile(r"^\d+", re.ASCII)),
        ),
        (
            r"SomeOf([Match(r'^\d+$'), str], min_valid=1, max_valid=1)",
            lambda: SomeOf([Match(r"^\d+$"), str], min_valid=1, max_valid=1),
        ),
    ],
    "Exclusive:required": [
        (
            "{Exclusive('a','g', required=True): int, Exclusive('b','g'): int}",
            lambda: {Exclusive("a", "g", required=True): int, Exclusive("b", "g"): int},
        )
    ],
    "default:non-json": [
        (
            "{Optional('a', default=datetime(2024,1,1)): object}",
            lambda: {Optional("a", default=dt.datetime(2024, 1, 1)): object},
        ),
        (
            "{Optional('a', default=b'x'): object}",
            lambda: {Optional("a", default=b"x"): object},
        ),
        (
            "{Optional('a', default=list): [int]}",
            lambda: {Optional("a", default=list): [int]},
        ),
    ],
    "Range:non-numeric": [
        ("Range(min='a', max='f')", lambda: Range(min="a", max="f")),
    ],
    # An infinite bound on its open end bounds nothing, yet only numbers pass it.
    "Range:infinite": [
        ("Range(min=-inf)", lambda: Range(min=-math.inf)),
        ("Range(max=inf)", lambda: Range(max=math.inf)),
        ("All(str, Range(min=-inf))", lambda: All(str, Range(min=-math.inf))),
        ("Clamp(min=-inf)", lambda: Clamp(min=-math.inf)),
    ],
    "custom:__probatio_json_format__": [
        ("validator with __probatio_json_format__='email'", lambda: FORMATTED)
    ],
    "custom:__probatio_encode_as__": [
        ("function with __probatio_encode_as__", lambda: described_port)
    ],
    "Self:top-level-seq": [("{'tree': [Self]}", lambda: {"tree": [Self]})],
    "map:Remove+closed": [("{Remove('a'): object}", lambda: {Remove("a"): object})],
    "map:Secret+default+description": [
        (
            "{Secret(Optional('t', default='x', description='d')): str}",
            lambda: {Secret(Optional("t", default="x", description="d")): str},
        )
    ],
    "seq:nested": [("[[int]]", lambda: [[int]])],
    "All:Maybe-range": [
        ("Maybe(All(int, Range(min=0)))", lambda: Maybe(All(int, Range(min=0))))
    ],
    "Any:enum-merge": [
        ("Any(In(['a']), In(['b']), None)", lambda: AnyOf(In(["a"]), In(["b"]), None))
    ],
    "Length:on-list": [("All(list, Length(max=2))", lambda: All(list, Length(max=2)))],
    "Length:on-dict": [("All(dict, Length(min=1))", lambda: All(dict, Length(min=1)))],
}


# Public names that are not schema building blocks: policies, codec entry points,
# sentinels, helpers. The completeness test skips these and the error classes;
# every other public name needs a row.
NOT_A_SCHEMA_NODE = {
    "BuildPolicy",
    "CompilePolicy",
    "get_build_policy",
    "set_build_policy",
    "get_compile_policy",
    "set_compile_policy",
    "current_context",
    "default_factory",
    "from_json_schema",
    "from_openapi",
    "to_json_schema",
    "to_openapi",
    "to_field_list",
    "UNSUPPORTED",
    "UNDEFINED",
    "Undefined",
    "Schemable",
    "VirtualPathComponent",
    "__version__",
    "probatio",
    "validate",
    "raises",
    "humanize_error",
    "validate_with_humanized_errors",
    "SchemaMixin",
    "is_dataclass",
    "Self",
}

# JSON-shaped probe values. Booleans and integral floats are in here on purpose:
# the classifier sets them apart, because Python and JSON disagree on them.
BATTERY: list[object] = [
    None,
    True,
    False,
    0,
    1,
    -1,
    2,
    3,
    4,
    5,
    6,
    7,
    9,
    10,
    11,
    12,
    50,
    80,
    99,
    100,
    101,
    150,
    180,
    181,
    200,
    255,
    256,
    1024,
    65535,
    65536,
    70000,
    -5,
    -90,
    -91,
    -180,
    1700000000,
    10**12,
    0.0,
    0.25,
    0.5,
    0.75,
    1.0,
    1.5,
    2.5,
    3.0,
    9.99,
    10.5,
    12.345,
    99.9,
    150.0,
    -0.5,
    -90.5,
    1e10,
    "",
    " ",
    "a",
    # ``$`` in a Python pattern also matches before a final newline, so the
    # ``Match:dollar`` row needs a value that ends in one.
    "a\n",
    # An Arabic-Indic digit: Python's ``\d`` takes it, ECMA-262's does not, so the
    # ``Match:ecma-classes`` rows need one.
    "\u0663",
    "b",
    "c",
    "A",
    "aa",
    "ab",
    "abc",
    "abcd",
    "ba",
    "xa",
    "bab",
    "abcdef",
    "Hello",
    "hello",
    "HELLO",
    "Hello World",
    " padded ",
    "a b",
    "a  b",
    "x",
    "xy",
    "yes",
    "no",
    "true",
    "false",
    "on",
    "off",
    "enable",
    "1",
    "0",
    "5",
    "42",
    "-3",
    "1.5",
    "12.34",
    "123.456",
    "0x1f",
    "ff",
    "FF",
    "zz",
    "#ff0000",
    "#fff",
    "red",
    "green",
    "blue",
    "auto",
    "manual",
    "RED",
    "LOW",
    "user@example.com",
    "not-an-email",
    "a@b",
    "https://example.com",
    "http://localhost",
    "http://example.com/path?q=1",
    "ftp://x",
    "example.com",
    "localhost",
    "sub.example.com",
    "-bad-.com",
    "192.168.1.1",
    "999.1.1.1",
    "::1",
    "2001:db8::1",
    "192.168.0.0/24",
    "10.0.0.1/8",
    "aa:bb:cc:dd:ee:ff",
    "AA-BB-CC-DD-EE-FF",
    "aabbccddeeff",
    "aabb.ccdd.eeff",
    "550e8400-e29b-41d4-a716-446655440000",
    "550e8400e29b41d4a716446655440000",
    "123e4567-e89b-12d3-a456-426614174000",
    "01ARZ3NDEKTSV4RRFFQ69G5FAV",
    "2024-01-02",
    "2024-01-02T03:04:05",
    "2024-01-02T03:04:05Z",
    "2024-01-02T03:04:05.123456Z",
    "2024-01-02T03:04:05+01:00",
    "2024-01-02 03:04:05",
    "03:04:05",
    "03:04",
    "03:04:05.5",
    "03:04:05Z",
    "2024-13-45",
    "02/01/2024",
    "20240102",
    "PT1H",
    "P1D",
    "P1DT2H",
    "01:30:00",
    "1:30",
    "90",
    "1h30m",
    "1 day",
    "Europe/Amsterdam",
    "UTC",
    "Mars/Olympus",
    "aGVsbG8=",
    "aGVsbG8",
    "!!!",
    "68656c6c6f",
    "4111111111111111",
    "4111 1111 1111 1111",
    "1234567890123456",
    "NL91ABNA0417164300",
    "GB82 WEST 1234 5698 7654 32",
    "+31612345678",
    "0612345678",
    "data:text/plain;base64,aGVsbG8=",
    "data:,x",
    "my-slug",
    "My Slug",
    "slug_1",
    "a.b",
    "[a-z]+",
    "(unclosed",
    '{"a": 1}',
    '{"a": "x"}',
    "[1, 2]",
    "not json",
    "a,b,c",
    "a, b",
    "prefix-x",
    "x-suffix",
    "/",
    "/tmp",  # noqa: S108  (a path to probe, never written to)
    "/nonexistent/path",
    "/dev/null",
    "/etc/hostname",
    "héllo",
    "日本",
    "tab\there",
    "new\nline",
    "a" * 300,
    [],
    [1],
    [2],
    [1, 2],
    [2, 1],
    [1, 1],
    [1, 2, 3],
    [3, 1, 2],
    ["a"],
    ["a", "b"],
    ["b", "a"],
    ["a", "a"],
    [1, "a"],
    ["a", 1],
    [None],
    [[1]],
    [[]],
    [1.5],
    [True],
    [{"a": 1}],
    ["a", "b", "c"],
    [1, 2, 3, 4, 5, 6],
    ["x"],
    [1, "a", None],
    ["a", None],
    {},
    {"a": 1},
    {"b": 2},
    {"a": 1, "b": 2},
    {"a": "x"},
    {"b": "y"},
    {"a": "x", "b": "y"},
    {"a": None},
    {"c": 3},
    {"a": 1, "c": 3},
    {"a": 1, "b": 2, "c": 3},
    {"a": 2, "b": 2},
    {"a": 2},
    {"type": "a"},
    {"type": "b"},
    {"type": "a", "x": 1},
    {"type": "b", "y": "s"},
    {"type": "c"},
    {"type": "a", "x": "s"},
    {"type": "a", "y": "s"},
    {"x": 1},
    {"name": "n"},
    {"name": "n", "port": 80},
    {"name": 1},
    {"port": 80},
    {"name": "n", "extra": 1},
    {"a": {"b": 1}},
    {"a": {"b": "x"}},
    {"a": {}},
    {"a": {"b": 1, "c": 2}},
    {"a": [1]},
    {"a": {"n": None}},
    {"a": {"n": []}},
    {"a": {"n": [{}]}},
    {"a": {"n": [{"n": []}]}},
    {"a": {"n": [{"a": {}}]}},
    {"a": {"n": [{"zzz": 1}]}},
    {"1": "x"},
    {"1": 1},
    {"x": 1, "y": 2},
    {"xa": 1},
    {"ax": 1},
    {"a": 1, "z": "q"},
    {"z": "q"},
    {"z": 1},
    {"value": 1},
    {"value": 1, "children": []},
    {"value": 1, "children": [{"value": 2, "children": []}]},
    {"value": 1, "children": [{"value": "x"}]},
    {"value": 1, "children": [1]},
    {"password": "s3cret"},
    {"password": 1},
    {"lat": 1.5},
    {"lat": 1.5, "lon": 2.5},
    {"lon": 2.5},
    {"old": 1},
    {"new": 1},
    {"old": 1, "new": 1},
    {"old": "x"},
    {"x": 1, "y": 0},
    {"x": 1, "y": 0, "label": "l"},
    {"x": 1, "label": None},
    {"x": "1"},
    {"y": 0},
    {"start": {"x": 1}},
    {"start": {"x": 1}, "tags": ["t"]},
    {"start": {"x": "q"}},
    {"start": {}},
    {"title": "t"},
    {"title": "t", "year": 1999},
    {"year": 1999},
    {"title": 1},
    {"name": "n", "password": "p"},
    {"name": "", "password": "p"},
]
