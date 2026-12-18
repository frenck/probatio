"""Tests for JSON Schema export."""

from __future__ import annotations

import collections
import datetime as dt
import enum
import itertools
import json
import math
import re
import typing
from decimal import Decimal

import jsonschema
import pytest

import probatio.codecs.jsonschema as codec_package
import probatio.codecs.jsonschema._encode as encoder_module
from probatio import (
    ALLOW_EXTRA,
    ASCII,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    UNSUPPORTED,
    UUID,
    Alias,
    All,
    AllOrNone,
    Alpha,
    Any,
    AsDate,
    AsDatetime,
    AsTime,
    AtLeastOne,
    AtMostOne,
    Base64,
    Boolean,
    ByteLength,
    Clamp,
    Coerce,
    Contains,
    Date,
    Datetime,
    DefaultTo,
    Email,
    EnsureList,
    Equal,
    ExactlyOne,
    ExactSequence,
    Exclusive,
    Extra,
    Forbidden,
    Fqdn,
    FqdnUrl,
    FromEpoch,
    Hostname,
    In,
    Inclusive,
    Invalid,
    IPAddress,
    IPNetwork,
    IPv4Address,
    IPv6Address,
    Length,
    Literal,
    Lower,
    MacAddress,
    Match,
    Maybe,
    Msg,
    MultipleOf,
    NotIn,
    Optional,
    Percentage,
    Port,
    Range,
    Remove,
    Required,
    RequiredIf,
    RequiredWith,
    RequiredWithout,
    Schema,
    SchemaError,
    Secret,
    Self,
    Slug,
    SomeOf,
    Switch,
    Time,
    TimeZone,
    TimeZoneInfo,
    Union,
    Unique,
    Url,
)
from probatio.codecs._shared import (
    UNIQUE_REASON,
    compile_ecma_pattern,
    overridden_base,
)
from probatio.codecs.jsonschema import from_json_schema, to_json_schema
from probatio.codecs.jsonschema._nodes import _ContainsCount, _Not, _WhenType
from probatio.codecs.openapi import to_openapi
from tests.codecs import call_overrides

if typing.TYPE_CHECKING:
    from collections.abc import Callable


def test_primitive_types() -> None:
    """Python types map to JSON Schema types."""
    assert to_json_schema(Schema(int)) == {"type": "integer"}
    assert to_json_schema(Schema(str)) == {"type": "string"}
    assert to_json_schema(Schema(float)) == {"type": "number"}
    assert to_json_schema(Schema(bool)) == {"type": "boolean"}


def test_mapping_with_markers() -> None:
    """A mapping exports properties, required, defaults, and additionalProperties."""
    schema = Schema(
        {
            Required("name"): str,
            Optional("port", default=8080): int,
        },
    )
    assert to_json_schema(schema) == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "port": {"type": "integer", "default": 8080},
        },
        "required": ["name"],
        "additionalProperties": False,
    }


def test_description_is_exported() -> None:
    """A marker description becomes the property description."""
    schema = Schema({Optional("name", description="the name"): str})
    assert to_json_schema(schema)["properties"]["name"]["description"] == "the name"


def test_allow_extra_sets_additional_properties() -> None:
    """ALLOW_EXTRA maps to additionalProperties true."""
    schema = Schema({"a": int}, extra=ALLOW_EXTRA)
    assert to_json_schema(schema)["additionalProperties"] is True


def test_type_key_becomes_additional_properties() -> None:
    """A type key maps to an additionalProperties schema."""
    schema = Schema({str: int})
    assert to_json_schema(schema)["additionalProperties"] == {"type": "integer"}


def test_list_export() -> None:
    """A single-element list exports an array with one items schema."""
    assert to_json_schema(Schema([int])) == {
        "type": "array",
        "items": {"type": "integer"},
    }


def test_list_of_several_types() -> None:
    """A multi-element list exports anyOf items."""
    result = to_json_schema(Schema([int, str]))
    assert result["items"] == {"anyOf": [{"type": "integer"}, {"type": "string"}]}


def test_in_becomes_enum() -> None:
    """In exports an enum, keeping the author's order for an ordered container."""
    assert to_json_schema(Schema(In(["b", "a"]))) == {"enum": ["b", "a"]}


def test_unordered_containers_emit_a_stable_order() -> None:
    """A set has no order, so its emitted enum/items are sorted for deterministic output."""
    assert to_json_schema(Schema(In({"c", "a", "b"}))) == {"enum": ["a", "b", "c"]}
    assert to_json_schema(Schema(NotIn(frozenset({4, 2, 3})))) == {
        "not": {"enum": [2, 3, 4]},
    }
    # A set of element schemas renders a stable anyOf regardless of iteration order.
    assert to_json_schema(Schema({Range(min=1), Range(min=2)}))["items"] == {
        "anyOf": [{"type": "number", "minimum": 1}, {"type": "number", "minimum": 2}],
    }


def test_range_bounds() -> None:
    """Range exports a number with minimum/maximum, with exclusive variants."""
    assert to_json_schema(Schema(Range(min=0, max=10))) == {
        "type": "number",
        "minimum": 0,
        "maximum": 10,
    }
    assert to_json_schema(Schema(Range(min=0, min_included=False))) == {
        "type": "number",
        "exclusiveMinimum": 0,
    }


def test_clamp_renders_its_range_like_openapi() -> None:
    """Clamp renders inclusive bounds, the value worth sending, as to_openapi does."""
    for schema in (
        Schema(Clamp(min=0, max=10)),
        Schema(All(int, Clamp(min=0, max=10))),
        Schema(Clamp(min=1)),
        Schema(Clamp(min=0.5, max=1.5)),
    ):
        document = to_json_schema(schema, strict=True)
        assert document == to_openapi(schema)
    assert to_json_schema(Schema(Clamp(min=0, max=10))) == {
        "type": "number",
        "minimum": 0,
        "maximum": 10,
    }


@pytest.mark.parametrize(
    ("validator", "bounds"),
    [
        (Clamp(min=True), {"type": "number", "minimum": 1}),
        (Clamp(max=False), {"type": "number", "maximum": 0}),
        (Range(min=True, max=5), {"type": "number", "minimum": 1, "maximum": 5}),
    ],
    ids=["clamp-min", "clamp-max", "range-min"],
)
def test_a_boolean_bound_renders_as_the_number_it_compares_as(
    validator: object, bounds: dict[str, int]
) -> None:
    """A bool bound is a number in Python, not in JSON; both encoders render one."""
    document = to_json_schema(Schema(validator), strict=True)
    jsonschema.Draft202012Validator.check_schema(document)
    assert document == bounds
    assert to_openapi(Schema(validator), strict=True) == bounds


@pytest.mark.parametrize(
    "validator",
    [
        Range(min=dt.datetime(2026, 1, 1), max=5),
        Clamp(min=dt.datetime(2026, 1, 1)),
    ],
    ids=["range", "clamp"],
)
def test_a_bound_with_no_numeric_form_is_refused_under_strict(
    validator: object,
) -> None:
    """A dropped bound widens the document: strict refuses, otherwise it is left out."""
    for encode in (to_json_schema, to_openapi):
        with pytest.raises(SchemaError, match="no JSON number form"):
            encode(Schema(validator), strict=True)
    expected = {"type": "number", "maximum": 5} if isinstance(validator, Range) else {}
    assert to_json_schema(Schema(validator)) == expected
    assert to_openapi(Schema(validator)) == expected


@pytest.mark.parametrize(
    ("validator", "bounds"),
    [
        (Clamp(min=0, max=math.inf), {"type": "number", "minimum": 0}),
        (Range(min=-math.inf, max=5), {"type": "number", "maximum": 5}),
        (Range(min=0, max=Decimal("Infinity")), {"type": "number", "minimum": 0}),
        (Range(min=Decimal("-Infinity"), max=3), {"type": "number", "maximum": 3}),
    ],
    ids=[
        "clamp-max-inf",
        "range-min-neg-inf",
        "decimal-infinity",
        "decimal-neg-infinity",
    ],
)
def test_an_infinite_bound_on_its_own_side_is_left_out(
    validator: object, bounds: dict[str, int]
) -> None:
    """An infinity on its own side bounds nothing: left out, exact, valid JSON."""
    for encode in (to_json_schema, to_openapi):
        document = encode(Schema(validator), strict=True)
        assert document == bounds
        json.dumps(document, allow_nan=False)


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        (Range(min=-math.inf), {"type": "number"}),
        (Range(max=math.inf), {"type": "number"}),
        (Range(min=-math.inf, max=math.inf), {"type": "number"}),
        (Clamp(min=-math.inf), {"type": "number"}),
        (
            All(str, Range(min=-math.inf)),
            {"allOf": [{"type": "string"}, {"type": "number"}]},
        ),
        (Range(), {}),
    ],
    ids=["min-neg-inf", "max-inf", "both", "clamp", "beside-str", "no-bound"],
)
def test_a_bound_that_bounds_nothing_still_types_the_value(
    validator: object, expected: dict[str, object]
) -> None:
    """Comparing with an infinity turns every non-number away; no bound passes all."""
    schema = Schema(validator)
    for encode in (to_json_schema, to_openapi):
        document = encode(schema, strict=True)
        assert document == expected
        reference = jsonschema.Draft202012Validator(document)
        for value in (-10, 1.5, "x", None, [1]):
            assert reference.is_valid(value) is _accepts(schema, value), value


def test_a_bound_that_bounds_nothing_keeps_its_type_beside_conflicting_parts() -> None:
    """With no merge each part stands alone, and the infinite bound still a number."""
    schema = Schema(All(Any(str, int), Any(str, float), Range(min=-math.inf)))
    for encode in (to_json_schema, to_openapi):
        document = encode(schema, strict=True)
        reference = jsonschema.Draft202012Validator(document)
        for value in ("x", 1.5, 3):
            assert reference.is_valid(value) is _accepts(schema, value), value


def test_a_bound_of_another_kind_does_not_type_the_value_as_a_number() -> None:
    """A string bound compares strings, so the document stays untyped (and reported)."""
    schema = Schema(Range(min="a", max="f"))

    assert _accepts(schema, "b")
    assert to_json_schema(schema) == {}
    assert to_openapi(schema) == {}


@pytest.mark.parametrize(
    "validator",
    [
        Clamp(min=math.inf),
        Range(max=-math.inf),
        Range(min=math.nan),
        Range(max=Decimal("1e1000")),
    ],
    ids=["min-inf", "max-neg-inf", "nan", "decimal-beyond-float"],
)
def test_a_bound_json_cannot_hold_is_refused_under_strict(validator: object) -> None:
    """Any other non-finite bound has no JSON number: strict refuses, else left out.

    The bound is still a number, so the validator still turns every non-number
    away, and the document keeps the type.
    """
    for encode in (to_json_schema, to_openapi):
        with pytest.raises(SchemaError, match="no JSON number form"):
            encode(Schema(validator), strict=True)
        assert encode(Schema(validator)) == {"type": "number"}


@pytest.mark.parametrize(
    "validator",
    [
        In([1.0, math.inf]),
        Literal(math.nan),
        Literal(Decimal("1e400")),
        In([Decimal("Infinity")]),
        Literal(Decimal("sNaN")),
        math.inf,
        math.nan,
        Range(min=Decimal("sNaN")),
        Clamp(max=Decimal("sNaN")),
    ],
    ids=[
        "enum-inf",
        "const-nan",
        "decimal-beyond-float",
        "decimal-inf",
        "snan",
        "bare-inf",
        "bare-nan",
        "range-snan",
        "clamp-snan",
    ],
)
def test_a_value_json_has_no_number_for_is_refused_under_strict(
    validator: object,
) -> None:
    """An infinity or NaN is no JSON number: never emitted raw, never a crash."""
    for encode in (to_json_schema, to_openapi):
        with pytest.raises(SchemaError):
            encode(Schema(validator), strict=True)
        json.dumps(encode(Schema(validator)), allow_nan=False)


@pytest.mark.parametrize(
    "document",
    [{"not": {"const": math.inf}}, {"not": {"enum": [1, math.inf]}}],
    ids=["const", "enum"],
)
def test_a_negation_with_no_json_form_opens_instead_of_rejecting_everything(
    document: dict[str, object],
) -> None:
    """A not around a widened subschema opens; it never becomes a reject-all."""
    schema = from_json_schema(document)
    assert schema(5) == 5
    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)
    assert to_json_schema(schema) == {}


def test_a_max_contains_over_a_widened_item_is_left_out() -> None:
    """A wider contains item makes maxContains reject valid arrays: it is dropped."""
    schema = from_json_schema(
        {"type": "array", "contains": {"enum": [1, math.inf]}, "maxContains": 1}
    )
    assert schema([1, 2]) == [1, 2]
    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)

    document = to_json_schema(schema)
    assert "maxContains" not in document
    jsonschema.Draft202012Validator(document).validate([1, 2])


def test_a_non_finite_default_is_left_out() -> None:
    """A default JSON cannot hold is left out; the document stays valid JSON."""
    schema = Schema({Optional("x", default=math.inf): float})
    for encode in (to_json_schema, to_openapi):
        document = encode(schema, strict=True)
        assert "default" not in document["properties"]["x"]
        json.dumps(document, allow_nan=False)


@pytest.mark.parametrize(
    ("schema", "document"),
    [
        (list[int], {"type": "array", "items": {"type": "integer"}}),
        (set[str], {"type": "array", "items": {"type": "string"}}),
        (tuple[int, ...], {"type": "array", "items": {"type": "integer"}}),
        (
            tuple[int, str],
            {
                "type": "array",
                "prefixItems": [{"type": "integer"}, {"type": "string"}],
                "items": False,
                "minItems": 2,
                "maxItems": 2,
            },
        ),
        (
            tuple[list[int], list[str]],
            {
                "type": "array",
                "prefixItems": [
                    {"type": "array", "items": {"type": "integer"}},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "items": False,
                "minItems": 2,
                "maxItems": 2,
            },
        ),
        (
            tuple[()],
            {"type": "array", "items": False, "minItems": 0, "maxItems": 0},
        ),
        (list[None], {"type": "array", "items": {"type": "null"}}),
        (list[...], {"type": "array"}),
        (
            dict[str, int],
            {
                "type": "object",
                "properties": {},
                "additionalProperties": {"type": "integer"},
            },
        ),
        (
            dict[str, typing.Any],
            {"type": "object", "properties": {}, "additionalProperties": {}},
        ),
        (
            All([str], Unique()),
            {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
        ),
    ],
    ids=[
        "list",
        "set",
        "tuple-homogeneous",
        "tuple-positional",
        "tuple-positional-generic",
        "tuple-empty",
        "list-of-none",
        "list-of-ellipsis",
        "dict",
        "dict-any",
        "unique-strings",
    ],
)
def test_a_parameterized_container_renders_as_it_validates(
    schema: object, document: dict[str, object]
) -> None:
    """A parameterized container renders as the array or object it validates."""
    assert to_json_schema(Schema(schema), strict=True) == document
    to_openapi(Schema(schema), openapi_version="3.1.0", strict=True)


_ENCODERS = pytest.mark.parametrize(
    "encode", [to_json_schema, to_openapi], ids=["json_schema", "openapi"]
)


@_ENCODERS
def test_a_nested_container_alias_reaches_the_custom_serializer(
    encode: typing.Callable[..., dict[str, object]],
) -> None:
    """``list[int]`` inside ``list[...]`` is offered to the hook as written."""
    inner = list[int]

    def custom(node: object) -> dict[str, str] | None:
        return {"type": "string"} if node is inner else None

    document = encode(Schema(list[inner]), custom_serializer=custom)

    assert document == {"type": "array", "items": {"type": "string"}}


@_ENCODERS
def test_a_converter_inside_a_container_alias_ends_the_pipeline(
    encode: typing.Callable[..., dict[str, object]],
) -> None:
    """``list[Annotated[int, Coerce(int)]]`` converts, so it is not intersected."""
    schema = Schema(All([str], list[typing.Annotated[int, Coerce(int)]]))

    assert schema(["1"]) == [1]
    assert encode(schema) == {"type": "array", "items": {"type": "string"}}
    with pytest.raises(SchemaError, match="converter"):
        encode(schema, strict=True)


@_ENCODERS
def test_a_container_alias_dropping_keys_ends_the_pipeline(
    encode: typing.Callable[..., dict[str, object]],
) -> None:
    """A ``dict[...]`` under ``REMOVE_EXTRA`` hands on fewer keys than it took."""
    schema = Schema(All(dict[int, int], Length(max=0)), extra=REMOVE_EXTRA)

    assert schema({"x": 1}) == {}
    assert "maxProperties" not in encode(schema)


def test_a_container_alias_translates_outside_an_encoder_call() -> None:
    """With no encoder call to keep it for, the translation is built afresh."""
    from probatio.codecs._describe import container_schema  # noqa: PLC0415

    assert container_schema(list[int], PREVENT_EXTRA) == [int]
    assert container_schema(int, PREVENT_EXTRA) is int


def test_equal_branches_collapse_only_when_equal_as_json() -> None:
    """``True`` and ``1`` are equal in Python, but two values on the wire."""
    assert to_json_schema(Schema(Any(True, 1))) == {
        "anyOf": [{"const": True}, {"const": 1}]
    }
    assert to_json_schema(Schema(Any(1, 1.0))) == {"const": 1}


def test_length_bounds() -> None:
    """Length exports its bounds on one typed branch per sized type."""
    assert to_json_schema(Schema(Length(min=1, max=3))) == {
        "anyOf": [
            {"type": "string", "minLength": 1, "maxLength": 3},
            {"type": "array", "minItems": 1, "maxItems": 3},
            {"type": "object", "minProperties": 1, "maxProperties": 3},
        ],
    }


def test_all_merges_subschemas() -> None:
    """All merges its validators into one schema."""
    assert to_json_schema(Schema(All(Coerce(int), Range(min=0)))) == {
        "type": "integer",
        "minimum": 0,
    }


def test_any_becomes_any_of() -> None:
    """Any exports anyOf."""
    assert to_json_schema(Schema(Any(int, str))) == {
        "anyOf": [{"type": "integer"}, {"type": "string"}],
    }


def test_a_single_branch_any_renders_as_its_branch() -> None:
    """One branch is exactly that branch, so no anyOf wraps it.

    The wrapper also unsettled a round trip: ``items: {"anyOf": [x]}`` decodes to
    the sequence ``[x]``, which renders as ``items: x``, one level flatter per
    trip until flat.
    """
    from probatio.validators import Union  # noqa: PLC0415

    assert to_json_schema(Schema(Any(int))) == {"type": "integer"}
    assert to_json_schema(Schema(Union(int))) == {"type": "integer"}

    document = to_json_schema(Schema([Any(Union(True))]))
    assert document == {"type": "array", "items": {"const": True}}
    assert to_json_schema(from_json_schema(document)) == document


def test_an_empty_any_renders_as_a_rejection() -> None:
    """``Any()`` accepts nothing; ``not: {}`` says so and is a valid schema.

    An empty ``anyOf`` would say the same, but the metaschema requires at least
    one branch, so a document carrying it is not a JSON Schema at all.
    """
    document = to_json_schema(Schema(Any()))
    assert document == {"not": {}}
    jsonschema.Draft202012Validator.check_schema(document)
    validator = jsonschema.Draft202012Validator(document)
    for value in (1, "x", None, [], {}):
        assert not validator.is_valid(value)


def test_match_exports_pattern() -> None:
    """Match exports an ECMA-compatible pattern unchanged."""
    assert to_json_schema(Schema(Match(r"^\d+$"))) == {
        "type": "string",
        "pattern": r"^\d+$",
    }


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?P<year>\d{4})",  # named group
        r"\A\d+\Z",  # Python-only anchors
        r"(?i)abc",  # global inline flag
        r"(?i:abc)",  # scoped inline flags
        r"(?-i:abc)",  # negated scoped flag
        r"(?i-s:abc)",  # mixed scoped flags
        r"(?#a comment)x",  # inline comment
        r"(?>\d+)",  # atomic group
        r"(\d)(?(1)a|b)",  # conditional
        r"a*+",  # possessive quantifier
    ],
)
def test_match_drops_a_python_only_pattern(pattern: str) -> None:
    """A pattern using Python-only regex syntax is dropped, leaving a valid string."""
    assert to_json_schema(Schema(Match(pattern))) == {"type": "string"}


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?:ab)+c",  # non-capturing group (valid ECMA, must not be dropped)
        r"a(?=b)",  # lookahead
        r"\}+",  # an escaped brace with a quantifier is not a possessive
    ],
)
def test_match_keeps_an_ecma_compatible_pattern(pattern: str) -> None:
    """An ECMA-compatible pattern is kept, anchored at the start like re.match."""
    assert to_json_schema(Schema(Match(pattern))) == {
        "type": "string",
        "pattern": f"^(?:{pattern})",
    }


def test_match_anchors_an_unanchored_pattern() -> None:
    """Match validates with re.match (start-anchored); the emitted pattern matches."""
    assert to_json_schema(Schema(Match(r"\d+"))) == {
        "type": "string",
        "pattern": r"^(?:\d+)",
    }


def test_match_leaves_an_already_anchored_pattern() -> None:
    """A pattern already anchored at the start is emitted unchanged."""
    assert to_json_schema(Schema(Match(r"^\d+$"))) == {
        "type": "string",
        "pattern": r"^\d+$",
    }


def test_match_bytes_pattern_renders_a_plain_string() -> None:
    """A bytes pattern has no JSON Schema, so it renders a string, not a crash."""
    assert to_json_schema(Schema(Match(re.compile(rb"\d+")))) == {"type": "string"}


def test_maybe_is_nullable() -> None:
    """Maybe exports anyOf with null."""
    assert to_json_schema(Schema(Maybe(int))) == {
        "anyOf": [{"type": "null"}, {"type": "integer"}],
    }


def test_named_validators() -> None:
    """Named string/bool validators export sensible JSON Schema."""
    assert to_json_schema(Schema(Boolean())) == {"type": "boolean"}
    assert to_json_schema(Schema(Lower)) == {"type": "string"}
    assert to_json_schema(Schema(Email)) == {"type": "string", "format": "email"}


def test_literal_const() -> None:
    """A literal exports as a const."""
    assert to_json_schema(Schema("on")) == {"const": "on"}


def test_none_is_null() -> None:
    """None exports as the null type."""
    assert to_json_schema(Schema(None)) == {"type": "null"}


def test_unknown_callable_is_open() -> None:
    """An arbitrary callable validator exports as an open schema."""
    assert to_json_schema(Schema(str.strip)) == {}


def test_container_types() -> None:
    """The dict and list types map to object and array."""
    assert to_json_schema(Schema(dict)) == {"type": "object"}
    assert to_json_schema(Schema(list)) == {"type": "array"}


def test_unknown_type_is_open() -> None:
    """A type with no JSON Schema mapping exports as an open schema."""

    class Custom:
        """A type with no JSON Schema equivalent."""

    assert to_json_schema(Schema(Custom)) == {}


def test_url_uses_uri_format() -> None:
    """Url and FqdnUrl export the uri format."""
    assert to_json_schema(Schema(Url)) == {"type": "string", "format": "uri"}
    assert to_json_schema(Schema(FqdnUrl)) == {"type": "string", "format": "uri"}


def test_one_sided_bounds() -> None:
    """Range and Length export only the bound that is set."""
    assert to_json_schema(Schema(Range(max=10))) == {"type": "number", "maximum": 10}
    assert to_json_schema(Schema(Range(max=5, max_included=False))) == {
        "type": "number",
        "exclusiveMaximum": 5,
    }
    assert to_json_schema(Schema(Length(min=1)))["anyOf"][0] == {
        "type": "string",
        "minLength": 1,
    }
    assert to_json_schema(Schema(Length(max=3)))["anyOf"][1] == {
        "type": "array",
        "maxItems": 3,
    }


def test_remove_key_stays_an_accepted_property() -> None:
    """A Remove key is stripped from output, but a present value is validated first.

    So input carrying it is valid, and the emitted schema must accept it rather
    than reject it as an extra key: it renders as an optional property with the
    value schema Remove would have checked.
    """
    schema = Schema({"a": int, Remove("debug"): bool})
    assert to_json_schema(schema)["properties"] == {
        "a": {"type": "integer"},
        "debug": {"type": "boolean"},
    }


def test_extra_key_becomes_additional_properties() -> None:
    """An Extra catch-all key exports as additionalProperties (a callable key)."""
    result = to_json_schema(Schema({"a": int, Extra: str}))
    assert result["properties"] == {"a": {"type": "integer"}}
    assert result["additionalProperties"] == {"type": "string"}


def test_empty_list_schema() -> None:
    """An empty list schema accepts only the empty array, not any array."""
    assert to_json_schema(Schema([])) == {"type": "array", "maxItems": 0}


def test_raw_schema_input() -> None:
    """A raw (uncompiled) schema can be converted directly."""
    assert to_json_schema({"a": int})["properties"]["a"] == {"type": "integer"}


def test_exact_sequence_uses_prefix_items() -> None:
    """ExactSequence exports a fixed-length prefixItems array."""
    assert to_json_schema(Schema(ExactSequence([int, str]))) == {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "items": False,
        "minItems": 2,
        "maxItems": 2,
    }


def test_unique_sets_unique_items() -> None:
    """Unique exports uniqueItems, merged into the array it guards."""
    assert to_json_schema(Schema(All([int], Unique()))) == {
        "type": "array",
        "items": {"type": "integer"},
        "uniqueItems": True,
    }


def test_contains_exports_contains() -> None:
    """Contains exports the JSON Schema contains keyword."""
    assert to_json_schema(Schema(Contains(5))) == {"contains": {"const": 5}}


def test_array_length_exports_item_count() -> None:
    """A Length guarding an array exports minItems/maxItems, not the string form."""
    assert to_json_schema(Schema(All([int], Length(min=1, max=2)))) == {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 1,
        "maxItems": 2,
    }


def test_object_length_exports_property_count() -> None:
    """A Length guarding an object exports minProperties/maxProperties."""
    assert to_json_schema(Schema(All({Required("a"): int}, Length(min=2)))) == {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "additionalProperties": False,
        "required": ["a"],
        "minProperties": 2,
    }


def test_string_length_keeps_the_string_form() -> None:
    """A Length guarding a string still exports minLength/maxLength."""
    assert to_json_schema(Schema(All(str, Length(min=1, max=5)))) == {
        "type": "string",
        "minLength": 1,
        "maxLength": 5,
    }


def test_date_exports_date_format() -> None:
    """Date with the default ISO format exports format date."""
    assert to_json_schema(Schema(Date())) == {"type": "string", "format": "date"}


def test_datetime_exports_date_time_format() -> None:
    """Datetime with the default ISO format exports format date-time."""
    assert to_json_schema(Schema(Datetime())) == {
        "type": "string",
        "format": "date-time",
    }


def test_temporal_custom_format_drops_the_format() -> None:
    """A custom strptime format has no JSON Schema equivalent, so it is a string."""
    assert to_json_schema(Schema(Datetime("%Y/%m/%d"))) == {"type": "string"}
    assert to_json_schema(Schema(Date("%d-%m-%Y"))) == {"type": "string"}


def test_datetime_round_trips_through_the_decoder() -> None:
    """to_json_schema(Datetime()) decodes into an RFC 3339 validator that re-encodes."""
    document = to_json_schema(Schema(Datetime()))
    decoded = from_json_schema(document)
    assert decoded("2024-01-01T00:00:00Z") == "2024-01-01T00:00:00Z"
    assert to_json_schema(decoded) == document


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        (AsDate(), {"type": "string", "format": "date"}),
        (AsTime(), {"type": "string", "format": "time"}),
        (AsDatetime(), {"type": "string", "format": "date-time"}),
    ],
)
def test_as_parsers_export_like_their_string_siblings(
    validator: object, expected: dict
) -> None:
    """The object-returning As* parsers export the same string schema as Date/Time."""
    assert to_json_schema(Schema(validator)) == expected


def test_as_parser_custom_format_drops_the_format() -> None:
    """An As* parser with a custom format has no JSON Schema equivalent: a string."""
    assert to_json_schema(Schema(AsDate(format="%d-%m-%Y"))) == {"type": "string"}


def test_as_datetime_round_trips_to_a_string_validator() -> None:
    """AsDatetime encodes to date-time, which decodes to a string RFC 3339 check."""
    decoded = from_json_schema(to_json_schema(Schema(AsDatetime())))
    assert decoded("2024-01-01T00:00:00+02:00") == "2024-01-01T00:00:00+02:00"


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        (IPv4Address(), {"type": "string", "format": "ipv4"}),
        (IPv6Address(), {"type": "string", "format": "ipv6"}),
        (UUID(), {"type": "string", "format": "uuid"}),
        (Hostname(), {"type": "string", "format": "hostname"}),
        (Fqdn(), {"type": "string", "format": "hostname"}),
        (IPAddress(), {"type": "string"}),
        (IPNetwork(), {"type": "string"}),
        (MacAddress(), {"type": "string"}),
        (TimeZone(), {"type": "string"}),
        (TimeZoneInfo(), {"type": "string"}),
        (Slug(), {"type": "string"}),
        (Time(), {"type": "string", "format": "time"}),
        (Port(), {"type": "integer", "minimum": 1, "maximum": 65535}),
        (Percentage(), {"type": "number", "minimum": 0, "maximum": 100}),
        (MultipleOf(5), {"type": "number", "multipleOf": 5}),
        (FromEpoch(), {"type": "number"}),
    ],
)
def test_new_validators_export(validator: object, expected: dict) -> None:
    """Each network/identifier/numeric validator exports its JSON Schema fragment."""
    assert to_json_schema(Schema(validator)) == expected


def test_secret_key_exports_write_only() -> None:
    """A Secret key marks its property writeOnly, JSON Schema's secret marker."""
    schema = Schema({Required(Secret("password")): str})
    assert to_json_schema(schema) == {
        "type": "object",
        "properties": {"password": {"type": "string", "writeOnly": True}},
        "additionalProperties": False,
        "required": ["password"],
    }


def test_secret_layer_description_is_kept() -> None:
    """A description carried on the Secret layer survives into the property."""
    schema = Schema({Required(Secret("password", description="the token")): str})
    prop = to_json_schema(schema)["properties"]["password"]
    assert prop["description"] == "the token"
    assert prop["writeOnly"] is True


def test_secret_around_a_type_key_is_rejected_by_the_codec() -> None:
    """A raw mapping with Secret around a type key is refused, like the compiler."""
    from probatio.error import SchemaError  # noqa: PLC0415

    with pytest.raises(SchemaError):
        to_json_schema({Secret(str): int})


def test_time_is_not_exported_as_datetime() -> None:
    """Time (a Datetime subclass) exports format time, not date-time."""
    assert to_json_schema(Schema(Time()))["format"] == "time"


def test_string_class_validators_export_string() -> None:
    """The character-class and affix validators export as a JSON Schema string."""
    assert to_json_schema(Schema(Alpha())) == {"type": "string"}
    assert to_json_schema(Schema(ByteLength(max=5))) == {"type": "string"}
    assert to_json_schema(Schema(ASCII())) == {"type": "string"}


def test_base64_exports_content_encoding() -> None:
    """Base64 exports a string with the contentEncoding keyword."""
    assert to_json_schema(Schema(Base64())) == {
        "type": "string",
        "contentEncoding": "base64",
    }


def test_called_format_factories_encode_to_format() -> None:
    """The called Email()/Url()/FqdnUrl() forms encode to their string format."""
    assert to_json_schema(Schema(Email())) == {"type": "string", "format": "email"}
    assert to_json_schema(Schema(Url())) == {"type": "string", "format": "uri"}
    assert to_json_schema(Schema(FqdnUrl())) == {"type": "string", "format": "uri"}


def test_equal_and_literal_encode_to_const() -> None:
    """Equal and Literal encode to a JSON Schema const."""
    assert to_json_schema(Schema(Equal(5))) == {"const": 5}
    assert to_json_schema(Schema(Literal("on"))) == {"const": "on"}


def test_null_has_one_spelling() -> None:
    """Every validator that accepts only None renders as ``{"type": "null"}``."""
    # ``{"const": null}`` says the same thing, but a round trip has to settle on
    # one document, and ``type: null`` is what ``None`` and ``Maybe`` already emit.
    for schema in (None, type(None), Literal(None), Equal(None)):
        assert to_json_schema(Schema(schema)) == {"type": "null"}


def test_a_null_round_trip_is_a_structural_fixpoint() -> None:
    """A null anywhere in a document decodes and re-encodes to the same document."""
    # Both spellings decode to the same validator, so the re-encoded document does
    # not flip between ``type: null`` and ``const: null`` on alternate trips.
    for schema in (
        Schema(Maybe(int)),
        Schema({"a": None, Optional("b"): Literal(None)}),
        Schema({Extra: None}),
        Schema([None]),
    ):
        document = to_json_schema(schema)
        assert to_json_schema(from_json_schema(document)) == document
    for document in (
        {"const": None},
        {"anyOf": [{"const": None}, {"type": "integer"}]},
    ):
        settled = to_json_schema(from_json_schema(document))
        assert settled == to_json_schema(from_json_schema(settled))


def test_not_in_encodes_to_not_enum() -> None:
    """NotIn encodes to a JSON Schema not over an enum."""
    assert to_json_schema(Schema(NotIn([2, 3]))) == {"not": {"enum": [2, 3]}}


def test_nested_required_default_propagates() -> None:
    """A schema-wide required default reaches nested dict values, like the engine."""
    schema = Schema({"outer": {"inner": int}}, required=True)
    result = to_json_schema(schema)
    assert result["required"] == ["outer"]
    assert result["properties"]["outer"]["required"] == ["inner"]


def test_nested_allow_extra_propagates() -> None:
    """ALLOW_EXTRA reaches nested dict values, so a nested object stays open."""
    schema = Schema({"outer": {"inner": int}}, extra=ALLOW_EXTRA)
    result = to_json_schema(schema)
    assert result["additionalProperties"] is True
    assert result["properties"]["outer"]["additionalProperties"] is True


def test_required_default_propagates_through_a_list() -> None:
    """The required default reaches a dict nested inside a list value."""
    schema = Schema({"a": [{"b": int}]}, required=True)
    item = to_json_schema(schema)["properties"]["a"]["items"]
    assert item["required"] == ["b"]


def test_required_default_propagates_into_variable_key_values() -> None:
    """The required default reaches a dict nested under a variable (type) key."""
    schema = Schema({str: {"b": int}}, required=True)
    additional = to_json_schema(schema)["additionalProperties"]
    assert additional["required"] == ["b"]


def test_required_with_default_stays_out_of_required() -> None:
    """A Required marker with a default does not demand presence (default fills it)."""
    result = to_json_schema(Schema({Required("n", default=5): int}))
    assert "required" not in result
    assert result["properties"]["n"] == {"type": "integer", "default": 5}


def test_remove_extra_renders_open() -> None:
    """REMOVE_EXTRA accepts extra keys on input, so it renders additionalProperties true."""
    result = to_json_schema(Schema({"a": int}, extra=REMOVE_EXTRA))
    assert result["additionalProperties"] is True


def test_multiple_variable_keys_merge_into_any_of() -> None:
    """Several variable keys merge into an additionalProperties anyOf, none dropped."""
    result = to_json_schema(Schema({str: int, int: str}))
    assert result["additionalProperties"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}],
    }


def test_non_string_literal_key_is_skipped() -> None:
    """A non-string literal key never matches a JSON key, so it is not emitted."""
    result = to_json_schema(Schema({"a": int, 1: str}))
    assert result["properties"] == {"a": {"type": "integer"}}


@pytest.mark.parametrize(
    ("key", "refusal"),
    [
        (Any(Coerce(int), Match(r"^x")), "cannot match a property name"),
        # The ``All`` itself is cut at the union, which may hand on an integer.
        (
            All(str, Any(Coerce(int), Match(r"^x"))),
            "a converter after another part",
        ),
    ],
    ids=["alone", "merged beside type string"],
)
def test_key_union_with_a_converting_branch_is_dropped(
    key: object, refusal: str
) -> None:
    """A union branch no name satisfies may still take names by converting them."""
    schema = Schema({key: int})

    assert "propertyNames" not in to_json_schema(schema)
    with pytest.raises(SchemaError, match=refusal):
        to_json_schema(schema, strict=True)


def test_first_matching_key_alone_decides_the_value() -> None:
    """A failing value is not retried against the next key that matches the name."""
    assert not _accepts_value(Schema({str: int, Extra: str}), {"a": "s"})
    assert not _accepts_value(Schema({str: object, Match(r"^a"): int}), {"a": "v"})


def _accepts_value(schema: Schema, data: dict[str, object]) -> bool:
    """Whether the schema validates the data."""
    try:
        schema(data)
    except Invalid:
        return False
    return True


@pytest.mark.parametrize(
    ("mapping", "paired"),
    [
        ({Match(r"^a"): int, Match(r"^b"): str}, False),
        ({str: object, Match(r"^a"): int}, False),
        ({Match(r"^a"): object, str: int}, False),
        ({str: int, Extra: str}, False),
        ({str: int, Match(r"^a"): int}, True),
    ],
    ids=[
        "two partial keys",
        "a universal key takes any value",
        "a partial key takes any value",
        "every key universal",
        "one value schema",
    ],
)
def test_merged_value_schemas_report_lost_pairing(
    mapping: dict[typing.Any, typing.Any],
    paired: bool,  # noqa: FBT001
) -> None:
    """One ``additionalProperties`` forgets which value goes with which key."""
    schema = Schema(mapping)

    if paired:
        to_json_schema(schema, strict=True)
    else:
        with pytest.raises(SchemaError, match="hold for different names"):
            to_json_schema(schema, strict=True)


def _identity(value: object) -> object:
    """Return the value unchanged: a key callable with no rendering."""
    return value


@pytest.mark.parametrize(
    "mapping",
    [
        {str: int, In(["A"], fold_case=True): int},
        {Forbidden(str): object, _identity: int},
    ],
    ids=["beside a universal key", "behind a forbidden universal key"],
)
def test_moot_key_is_never_rendered(mapping: dict[typing.Any, typing.Any]) -> None:
    """A key whose constraint cannot matter is not rendered, so strict does not refuse."""
    assert "propertyNames" not in to_json_schema(Schema(mapping), strict=True)


def test_literal_key_that_may_equal_a_name_never_narrows() -> None:
    """``UserString("a")`` matches the name ``a``, so the object stays open to it."""
    schema = Schema({collections.UserString("a"): int})
    document = to_json_schema(schema)

    assert schema({"a": 1}) == {"a": 1}
    assert jsonschema.Draft202012Validator(document).is_valid({"a": 1})
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True)


class _NameSubclass(str):
    """A ``str`` subclass, a key that spells its own name."""

    __slots__ = ()


class _NameEnum(enum.StrEnum):
    """A ``StrEnum``, whose member spells its value as its name."""

    A = "a"


# Keys that compare equal to the name ``a`` without being a plain ``str``, each
# marker they may sit under, the keys that close or open the object beside them,
# and the values the document is compared against the schema on.
_STRING_LIKE_KEYS = {
    "UserString": collections.UserString("a"),
    "str subclass": _NameSubclass("a"),
    "StrEnum": _NameEnum.A,
}
_STRING_LIKE_MARKERS = {
    "Remove": Remove,
    "Required": Required,
    "Optional": Optional,
    "Forbidden": Forbidden,
    "bare": lambda key: key,
}
_STRING_LIKE_NEIGHBOURS: dict[str, dict[typing.Any, typing.Any]] = {
    "alone": {},
    "Forbidden(str)": {Forbidden(str): object},
    "Extra": {Extra: str},
    "str key": {str: str},
    "Any of names": {Optional(Any("a", "b")): str},
    "Remove(str)": {Remove(str): str},
}
_STRING_LIKE_SAMPLES = [{}, {"a": 1}, {"a": "x"}, {"b": 1}, {"b": "x"}]


@pytest.mark.parametrize("extra", [ALLOW_EXTRA, REMOVE_EXTRA, PREVENT_EXTRA])
@pytest.mark.parametrize(
    "neighbours", _STRING_LIKE_NEIGHBOURS.values(), ids=list(_STRING_LIKE_NEIGHBOURS)
)
@pytest.mark.parametrize(
    "marker", _STRING_LIKE_MARKERS.values(), ids=list(_STRING_LIKE_MARKERS)
)
@pytest.mark.parametrize("key", _STRING_LIKE_KEYS.values(), ids=list(_STRING_LIKE_KEYS))
def test_a_key_equal_to_a_name_never_narrows(
    key: typing.Any,
    marker: typing.Callable[[typing.Any], typing.Any],
    neighbours: dict[typing.Any, typing.Any],
    extra: int,
) -> None:
    """A key equal to a name, not a ``str``, renders exact or wider, and strict sees it."""
    schema = Schema({marker(key): int, **neighbours}, extra=extra)
    validator = jsonschema.Draft202012Validator(to_json_schema(schema))

    exact = True
    for sample in _STRING_LIKE_SAMPLES:
        accepted = _accepts(schema, dict(sample))
        assert validator.is_valid(sample) or not accepted, sample
        exact = exact and validator.is_valid(sample) == accepted

    if not exact:
        with pytest.raises(SchemaError):
            to_json_schema(schema, strict=True)


def test_a_removed_key_equal_to_a_name_stays_open_beside_a_forbidden_rest() -> None:
    """``Remove(UserString("a"))`` takes ``a`` before ``Forbidden(str)`` is tried."""
    schema = Schema({Remove(collections.UserString("a")): int, Forbidden(str): object})

    assert schema({"a": 1}) == {}
    assert to_json_schema(schema) == {
        "type": "object",
        "properties": {},
        "additionalProperties": {"type": "integer"},
    }
    with pytest.raises(SchemaError, match="Remove key that does not match every name"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("group", "sample"),
    [(Inclusive, {"a": 1}), (Exclusive, {"a": 1, "c": "x"})],
    ids=["Inclusive", "Exclusive"],
)
def test_a_group_member_a_key_equal_to_a_name_may_take_is_dropped(
    group: type[Inclusive], sample: dict[str, typing.Any]
) -> None:
    """``UserString("a")`` may take ``a`` before the group's ``Any`` is tried."""
    schema = Schema(
        {
            collections.UserString("a"): int,
            group(Any("a", "b"), "g"): str,
            group("c", "g"): str,
        }
    )

    assert _accepts(schema, dict(sample))
    assert jsonschema.Draft202012Validator(to_json_schema(schema)).is_valid(sample)


def test_a_forbidden_key_equal_to_a_name_before_a_remove_is_reported() -> None:
    """A looked-up ``Forbidden`` hides a name from a ``Remove``, which strict refuses."""
    schema = Schema({Forbidden(collections.UserString("a")): int, Remove(str): str})

    with pytest.raises(Invalid):
        schema({"a": "x"})
    with pytest.raises(SchemaError, match="Forbidden key of an unknown name"):
        to_json_schema(schema, strict=True)


def test_required_non_string_literal_key_is_reported() -> None:
    """A required non-string key rejects every JSON object, which strict refuses."""
    schema = Schema({Required(1): str})

    assert to_json_schema(schema) == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    with pytest.raises(SchemaError, match="no property name can be"):
        to_json_schema(schema, strict=True)


def test_empty_description_is_emitted() -> None:
    """An empty-string description is a real description, not dropped as falsy."""
    result = to_json_schema(Schema({Optional("a", description=""): int}))
    assert result["properties"]["a"]["description"] == ""


def test_forbidden_type_key_closes_the_object() -> None:
    """Forbidden(str) rejects every string key at runtime, so the schema closes."""
    result = to_json_schema(Schema({"a": int, Forbidden(str): object}))
    assert result["properties"] == {"a": {"type": "integer"}}
    assert result["additionalProperties"] is False


def test_forbidden_type_key_closes_over_allow_extra() -> None:
    """A Forbidden type key closes the object even under ALLOW_EXTRA."""
    result = to_json_schema(Schema({Forbidden(str): object}, extra=ALLOW_EXTRA))
    assert result["additionalProperties"] is False


def test_self_exports_a_recursive_ref() -> None:
    """A Self reference exports as a $ref to the document root, not an open schema."""
    from probatio import Self  # noqa: PLC0415

    schema = Schema({"name": str, Optional("children"): [Self]})
    result = to_json_schema(schema)
    assert result["properties"]["children"]["items"] == {"$ref": "#"}


def test_all_with_colliding_keywords_uses_all_of() -> None:
    """Two validators disagreeing on a keyword fall back to allOf, not last-writer-wins."""
    result = to_json_schema(Schema(All(Any(int, str), Any(str, float))))
    assert result == {
        "allOf": [
            {"anyOf": [{"type": "integer"}, {"type": "string"}]},
            {"anyOf": [{"type": "string"}, {"type": "number"}]},
        ],
    }


def test_all_without_collisions_still_merges() -> None:
    """Non-colliding validators keep the compact single-object merge."""
    assert to_json_schema(Schema(All(int, Range(min=0)))) == {
        "type": "integer",
        "minimum": 0,
    }


def test_all_with_agreeing_keywords_merges() -> None:
    """Two validators saying the same thing about a keyword merge, not allOf."""
    assert to_json_schema(Schema(All(str, Match("^x")))) == {
        "type": "string",
        "pattern": "^x",
    }


def test_all_with_disagreeing_values_for_a_keyword_uses_all_of() -> None:
    """Two validators that disagree on a keyword's value each keep their branch."""
    assert to_json_schema(Schema(All(Match("^a"), Match("b$")))) == {
        "allOf": [
            {"type": "string", "pattern": "^a"},
            {"type": "string", "pattern": "^(?:b$)"},
        ],
    }


def test_all_agreeing_only_under_python_equality_keeps_both_branches() -> None:
    """``1`` and ``true`` are different JSON values, however Python compares them.

    A decoded conjunction of the two rejects every value. Merged under Python
    equality it would render as a satisfiable ``{"const": true}``.
    """
    for document in (
        {"allOf": [{"const": 1}, {"const": True}]},
        {"allOf": [{"enum": [1]}, {"enum": [True]}]},
    ):
        assert to_json_schema(from_json_schema(document)) == document


def test_a_typed_pattern_round_trip_is_a_structural_fixpoint() -> None:
    """The document a decoded pattern renders to is the one it was decoded from.

    ``{"type": "string", "pattern": ...}`` decodes to ``All(str, pattern)``. Were
    that rendered as an ``allOf``, the document would nest one level deeper on
    every trip, forever, while staying behaviorally the same.
    """
    for schema in (
        Schema(Match("^a")),
        Schema({"x": All(str, Match("^x"), Length(max=3))}),
        Schema(All(Match("^a"), Match("b$"))),
    ):
        document = to_json_schema(schema)
        assert to_json_schema(from_json_schema(document)) == document


def test_enum_with_a_datetime_member_stays_serializable() -> None:
    """An In holding a datetime renders ISO strings, not raw datetimes."""
    from datetime import datetime  # noqa: PLC0415

    result = to_json_schema(Schema(In([datetime(2020, 1, 1)])))
    assert result == {"enum": ["2020-01-01T00:00:00"]}


def test_enum_with_enum_members_renders_their_values() -> None:
    """An In holding Enum members renders the member values."""
    from enum import Enum  # noqa: PLC0415

    class Color(Enum):
        RED = "red"
        BLUE = "blue"

    assert to_json_schema(Schema(In([Color.RED, Color.BLUE]))) == {
        "enum": ["red", "blue"],
    }


def test_const_with_a_decimal_renders_a_float() -> None:
    """An Equal holding a Decimal renders a float const, not a raw Decimal."""
    assert to_json_schema(Schema(Equal(Decimal("1.5")))) == {"const": 1.5}


def test_enum_with_tuples_renders_lists() -> None:
    """An In holding tuples renders JSON arrays (the wire form)."""
    assert to_json_schema(Schema(In([(1, 2), (3, 4)]))) == {"enum": [[1, 2], [3, 4]]}


def test_datetime_default_renders_iso() -> None:
    """A datetime default renders its ISO string rather than a raw datetime."""
    from datetime import datetime  # noqa: PLC0415

    schema = Schema({Optional("t", default=datetime(2020, 1, 1)): object})
    assert to_json_schema(schema)["properties"]["t"]["default"] == "2020-01-01T00:00:00"


def test_unrepresentable_default_is_omitted() -> None:
    """A default with no JSON form is dropped rather than emitted raw."""
    schema = Schema({Optional("t", default=b"raw"): object})
    assert "default" not in to_json_schema(schema)["properties"]["t"]


def test_non_numeric_range_bound_is_omitted() -> None:
    """A non-numeric Range bound has no JSON keyword, so it is omitted."""
    from datetime import datetime  # noqa: PLC0415

    assert to_json_schema(Schema(Range(min=datetime(2020, 1, 1)))) == {}


def test_unrepresentable_enum_member_widens_to_open() -> None:
    """A member with no JSON form drops the enum to an open schema, not a crash."""
    assert to_json_schema(Schema(In([b"bytes"]))) == {}


def test_cyclic_raw_schema_is_a_clean_error() -> None:
    """A raw dict that references itself is refused, not a bare RecursionError."""
    from probatio.error import SchemaError  # noqa: PLC0415

    node: dict[object, object] = {"v": int}
    node["next"] = node
    with pytest.raises(SchemaError, match="references itself"):
        to_json_schema(node)


def test_const_with_a_dict_renders_json_safe_values() -> None:
    """A dict const renders with each value made JSON-safe (a datetime to ISO)."""
    from datetime import datetime  # noqa: PLC0415

    result = to_json_schema(Schema(Equal({"when": datetime(2020, 1, 1)})))
    assert result == {"const": {"when": "2020-01-01T00:00:00"}}


def test_const_with_a_non_string_dict_key_widens_to_open() -> None:
    """A dict const with a non-string key has no JSON object form, so it opens."""
    assert to_json_schema(Schema(Equal({1: "a"}))) == {}


def test_const_with_an_unrepresentable_dict_value_widens_to_open() -> None:
    """A dict const holding an unrepresentable value opens rather than crashing."""
    assert to_json_schema(Schema(Equal({"a": b"raw"}))) == {}


def test_alias_emits_every_accepted_name() -> None:
    """An aliased key renders each of its accepted names as a property."""
    from probatio.markers import Alias  # noqa: PLC0415

    result = to_json_schema(Schema({Alias("name", "userName"): str}))
    assert result["properties"] == {
        "name": {"type": "string"},
        "userName": {"type": "string"},
    }
    assert "allOf" not in result


def test_required_alias_demands_one_name() -> None:
    """A required Alias adds an anyOf requiring at least one of its names."""
    from probatio.markers import Alias  # noqa: PLC0415

    result = to_json_schema(Schema({Alias("name", "userName", required=True): str}))
    assert result["allOf"] == [
        {"anyOf": [{"required": ["name"]}, {"required": ["userName"]}]},
    ]


def test_inclusive_group_is_all_or_none() -> None:
    """An Inclusive group renders a dependentRequired sibling, all-or-none members."""
    from probatio.markers import Inclusive  # noqa: PLC0415

    schema = Schema({Inclusive("a", "g"): int, Inclusive("b", "g"): int})
    assert to_json_schema(schema)["dependentRequired"] == {"a": ["b"], "b": ["a"]}


def test_exclusive_group_is_at_most_one() -> None:
    """An Exclusive group forbids more than one member being present."""
    from probatio.markers import Exclusive  # noqa: PLC0415

    schema = Schema({Exclusive("a", "g"): int, Exclusive("b", "g"): int})
    assert to_json_schema(schema)["allOf"] == [
        {"not": {"anyOf": [{"required": ["a", "b"]}]}},
    ]


def test_required_exclusive_group_is_exactly_one() -> None:
    """A required Exclusive group (no default) demands exactly one member."""
    from probatio.markers import Exclusive  # noqa: PLC0415

    schema = Schema(
        {Exclusive("a", "g", required=True): int, Exclusive("b", "g"): int},
    )
    assert to_json_schema(schema)["allOf"] == [
        {"oneOf": [{"required": ["a"]}, {"required": ["b"]}]},
    ]


def test_required_exclusive_group_with_default_stays_at_most_one() -> None:
    """A default fills the empty group, so a required-with-default group is at-most-one."""
    from probatio.markers import Exclusive  # noqa: PLC0415

    schema = Schema(
        {
            Exclusive("a", "g", required=True, default=1): int,
            Exclusive("b", "g"): int,
        },
    )
    result = to_json_schema(schema)
    assert result["properties"]["a"]["default"] == 1
    assert result["allOf"] == [{"not": {"anyOf": [{"required": ["a", "b"]}]}}]


def test_single_member_groups_add_no_vacuous_constraint() -> None:
    """A one-member Inclusive or at-most-one Exclusive group needs no constraint."""
    from probatio.markers import Exclusive, Inclusive  # noqa: PLC0415

    assert "dependentRequired" not in to_json_schema(Schema({Inclusive("a", "g"): int}))
    assert "allOf" not in to_json_schema(Schema({Exclusive("a", "g"): int}))


def test_required_alias_with_default_adds_no_constraint() -> None:
    """A required Alias with a default fills the empty case, so it demands no name."""
    from probatio.markers import Alias  # noqa: PLC0415

    schema = Schema({Alias("name", "userName", required=True, default=5): int})
    result = to_json_schema(schema)
    assert "allOf" not in result
    assert result["properties"]["name"]["default"] == 5


def test_any_key_emits_every_listed_name() -> None:
    """An Any key over literal names renders each name as a property, not a variable key."""
    result = to_json_schema(Schema({Any("hours", "minutes"): int}))
    assert result["properties"] == {
        "hours": {"type": "integer"},
        "minutes": {"type": "integer"},
    }
    assert result["additionalProperties"] is False
    assert "allOf" not in result


def test_required_any_key_demands_one_name() -> None:
    """A required Any key adds an anyOf requiring at least one of its names."""
    result = to_json_schema(
        Schema(
            {Required(Any("hours", "minutes", "seconds")): int, Optional("name"): str}
        )
    )
    assert sorted(result["properties"]) == ["hours", "minutes", "name", "seconds"]
    assert "required" not in result
    assert result["allOf"] == [
        {
            "anyOf": [
                {"required": ["hours"]},
                {"required": ["minutes"]},
                {"required": ["seconds"]},
            ],
        },
    ]


def test_required_any_key_follows_the_schema_required_default() -> None:
    """A bare Any key on a required=True schema demands a name like a bare literal key."""
    result = to_json_schema(Schema({Any("a", "b"): int}, required=True))
    assert result["allOf"] == [{"anyOf": [{"required": ["a"]}, {"required": ["b"]}]}]


def test_required_any_key_with_default_adds_no_constraint() -> None:
    """A required Any key with a default fills the empty case, so it demands no name."""
    result = to_json_schema(Schema({Required(Any("a", "b"), default=1): int}))
    assert "allOf" not in result
    assert result["properties"]["a"]["default"] == 1
    assert result["properties"]["b"]["default"] == 1


def test_any_key_with_a_description_decorates_every_name() -> None:
    """A description on an Any key lands on each of its properties."""
    result = to_json_schema(Schema({Optional(Any("a", "b"), description="d"): int}))
    assert result["properties"]["a"]["description"] == "d"
    assert result["properties"]["b"]["description"] == "d"


def test_any_key_over_validators_stays_a_variable_key() -> None:
    """An Any key holding a type or validator is a variable key, not a set of names."""
    result = to_json_schema(Schema({Required(Any("a", str)): int}))
    assert result["properties"] == {}
    assert result["additionalProperties"] == {"type": "integer"}
    assert "allOf" not in result


@pytest.mark.parametrize(
    "schema",
    [
        Schema({"hours": str, Any("hours", "minutes"): int}),
        Schema({Any("hours", "minutes"): int, "hours": str}),
    ],
    ids=["literal_first", "any_first"],
)
def test_literal_key_wins_over_an_any_key_listing_the_same_name(schema: Schema) -> None:
    """A literal key is matched ahead of an Any key, so its value schema is the one emitted."""
    result = to_json_schema(schema)
    assert result["properties"] == {
        "hours": {"type": "string"},
        "minutes": {"type": "integer"},
    }
    schema({"hours": "text"})
    assert jsonschema.Draft202012Validator(result).is_valid({"hours": "text"})


def test_any_key_names_a_repeated_name_once() -> None:
    """A name listed twice in an Any key is one property and one required branch."""
    result = to_json_schema(Schema({Required(Any("a", "a", "b")): int}))
    assert sorted(result["properties"]) == ["a", "b"]
    assert result["allOf"] == [
        {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
    ]


def test_any_key_gives_each_name_its_own_property() -> None:
    """Editing one emitted property does not reach the others the key expanded into."""
    result = to_json_schema(Schema({Any("a", "b"): int}))
    assert result["properties"]["a"] is not result["properties"]["b"]

    result["properties"]["a"]["description"] = "only a"
    assert "description" not in result["properties"]["b"]


def test_any_key_never_narrows() -> None:
    """The emitted document accepts exactly what the mapping accepts."""
    schema = Schema({Required(Any("hours", "minutes")): int, Optional("name"): str})
    validator = jsonschema.Draft202012Validator(to_json_schema(schema))
    for value in (
        {"hours": 1},
        {"minutes": 2, "name": "tea"},
        {"hours": 1, "minutes": 2},
    ):
        schema(value)
        assert validator.is_valid(value)
    for value in ({}, {"name": "tea"}, {"hours": "x"}):
        with pytest.raises(Invalid):
            schema(value)
        assert not validator.is_valid(value)


# Home Assistant's intent slot schemas, as they key a duration or a target on an
# ``Any`` over literal slot names. ``cv.positive_int`` is
# ``All(Coerce(int), Range(min=0))``; the string validators render as ``str``.
_POSITIVE_INT = All(Coerce(int), Range(min=0))
_HA_START_TIMER = {
    Required(Any("hours", "minutes", "seconds")): _POSITIVE_INT,
    Optional("name"): str,
    Optional("conversation_command"): str,
}
_HA_CANCEL_TIMER = {
    Any("start_hours", "start_minutes", "start_seconds"): _POSITIVE_INT,
    Optional("name"): str,
    Optional("area"): str,
}
_HA_INCREASE_TIMER = {
    Any("hours", "minutes", "seconds"): _POSITIVE_INT,
    Any("start_hours", "start_minutes", "start_seconds"): _POSITIVE_INT,
    Optional("name"): str,
    Optional("area"): str,
}
_HA_SERVICE_INTENT = {
    Any("name", "area", "floor"): str,
    Optional("domain"): [In(["light"])],
    Optional("preferred_area_id"): str,
    Optional("preferred_floor_id"): str,
}


def test_home_assistant_start_timer_lists_every_duration_slot() -> None:
    """HassStartTimer names hours, minutes, and seconds and demands one of them."""
    duration = {"type": "integer", "minimum": 0}
    assert to_json_schema(Schema(_HA_START_TIMER)) == {
        "type": "object",
        "properties": {
            "hours": duration,
            "minutes": duration,
            "seconds": duration,
            "name": {"type": "string"},
            "conversation_command": {"type": "string"},
        },
        "additionalProperties": False,
        "allOf": [
            {
                "anyOf": [
                    {"required": ["hours"]},
                    {"required": ["minutes"]},
                    {"required": ["seconds"]},
                ],
            },
        ],
    }


def test_home_assistant_start_timer_document_agrees_with_the_schema() -> None:
    """The HassStartTimer document accepts and rejects exactly what the schema does."""
    schema = Schema(_HA_START_TIMER)
    validator = jsonschema.Draft202012Validator(to_json_schema(schema))
    for value in ({"minutes": 5}, {"hours": 1, "seconds": 2, "name": "tea"}):
        schema(value)
        assert validator.is_valid(value)
    for value in ({}, {"name": "tea"}, {"minutes": -1}):
        with pytest.raises(Invalid):
            schema(value)
        assert not validator.is_valid(value)


def test_home_assistant_optional_duration_slots_add_no_constraint() -> None:
    """HassCancelTimer's bare Any key lists its slots without demanding one."""
    result = to_json_schema(Schema(_HA_CANCEL_TIMER))
    assert sorted(result["properties"]) == [
        "area",
        "name",
        "start_hours",
        "start_minutes",
        "start_seconds",
    ]
    assert "allOf" not in result


def test_home_assistant_increase_timer_keeps_both_any_keys() -> None:
    """HassIncreaseTimer's two Any keys each expand into their own slots."""
    result = to_json_schema(Schema(_HA_INCREASE_TIMER))
    assert sorted(result["properties"]) == [
        "area",
        "hours",
        "minutes",
        "name",
        "seconds",
        "start_hours",
        "start_minutes",
        "start_seconds",
    ]


def test_home_assistant_service_intent_lists_every_target_slot() -> None:
    """A service intent's name, area, and floor slots are properties, not a variable key."""
    result = to_json_schema(Schema(_HA_SERVICE_INTENT))
    assert result["properties"]["floor"] == {"type": "string"}
    assert result["additionalProperties"] is False


@pytest.mark.parametrize(
    "slots",
    [_HA_START_TIMER, _HA_CANCEL_TIMER, _HA_INCREASE_TIMER, _HA_SERVICE_INTENT],
    ids=["start_timer", "cancel_timer", "increase_timer", "service_intent"],
)
def test_home_assistant_slots_name_the_same_properties_as_openapi(slots: dict) -> None:
    """Both codecs list the same slot names, so a tool schema reads the same either way."""
    schema = Schema(slots)
    assert set(to_json_schema(schema)["properties"]) == set(
        to_openapi(schema)["properties"]
    )


# A group member is usually a literal key, but it can be an ``Any`` over literal
# names, which the engine counts as one member satisfied by any of those names
# (a documented deviation from voluptuous). Both codecs used to expand the names
# into properties and then drop the group constraint, so the emitted document
# accepted input the schema rejects.
_ANY_GROUP_SCHEMAS = {
    "inclusive": {Inclusive(Any("a", "b"), "g"): int, Inclusive("c", "g"): int},
    "exclusive": {Exclusive(Any("a", "b"), "g"): int, Exclusive("c", "g"): int},
    "exclusive_required": {
        Exclusive(Any("a", "b"), "g", required=True): int,
        Exclusive("c", "g", required=True): int,
    },
    "inclusive_three_members": {
        Inclusive(Any("a", "b"), "g"): int,
        Inclusive("c", "g"): int,
        Inclusive("d", "g"): int,
    },
    "inclusive_lone_member": {Inclusive(Any("a", "b"), "g"): int},
}


@pytest.mark.parametrize("slots", _ANY_GROUP_SCHEMAS.values(), ids=_ANY_GROUP_SCHEMAS)
def test_a_group_keyed_on_an_any_agrees_with_the_schema(slots: dict) -> None:
    """The emitted document accepts and rejects exactly what the mapping does."""
    schema = Schema(slots)
    validator = jsonschema.Draft202012Validator(to_json_schema(schema))

    names = ["a", "b", "c", "d"]
    for size in range(len(names) + 1):
        for combination in itertools.combinations(names, size):
            value = dict.fromkeys(combination, 1)
            try:
                schema(dict(value))
                accepts = True
            except Invalid:
                accepts = False
            assert validator.is_valid(value) is accepts, value


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        pytest.param(
            AtLeastOne("a", "b"),
            {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
            id="at_least_one",
        ),
        pytest.param(
            ExactlyOne("a", "b"),
            {"oneOf": [{"required": ["a"]}, {"required": ["b"]}]},
            id="exactly_one",
        ),
        pytest.param(
            AtMostOne("a", "b"),
            {"not": {"anyOf": [{"required": ["a", "b"]}]}},
            id="at_most_one",
        ),
        pytest.param(
            AllOrNone("a", "b"),
            {"dependentRequired": {"a": ["b"], "b": ["a"]}},
            id="all_or_none",
        ),
        pytest.param(AtMostOne("a"), {}, id="at_most_one_constrains_nothing_alone"),
        pytest.param(AllOrNone("a"), {}, id="all_or_none_constrains_nothing_alone"),
    ],
)
def test_key_presence_rules_reach_the_document(
    validator: object, expected: dict[str, object]
) -> None:
    """A rule beside the mapping is rendered, not dropped.

    Losing one leaves a document that accepts combinations the schema rejects,
    which is the wrong direction for a constraint to go missing in.
    """
    base = Schema({Optional("a"): str, Optional("b"): str})
    rendered = to_json_schema(Schema(All(validator, base)))

    assert {key: rendered[key] for key in expected} == expected


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        pytest.param(
            RequiredWith("a", "b"),
            {"dependentRequired": {"a": ["b"]}},
            id="required_with_one_trigger",
        ),
        pytest.param(
            RequiredWith(["a", "b"], "c", mode="all"),
            {
                "anyOf": [
                    {"not": {"required": ["a", "b"]}},
                    {"required": ["c"]},
                ],
            },
            id="required_with_every_trigger",
        ),
        pytest.param(
            RequiredWithout("a", "b"),
            {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
            id="required_without",
        ),
        pytest.param(
            RequiredIf({"a": "x"}, "b"),
            {
                "anyOf": [
                    {"not": {"properties": {"a": {"const": "x"}}, "required": ["a"]}},
                    {"required": ["b"]},
                ],
            },
            id="required_if",
        ),
    ],
)
def test_conditional_required_rules_reach_the_document(
    validator: object, expected: dict[str, object]
) -> None:
    """A rule that makes one key depend on another is rendered, not dropped.

    An implication is spelled with ``anyOf``/``not`` rather than ``if``/``then``
    so the same shape serves OpenAPI 3.0, which has the first and not the second.
    """
    base = Schema({Optional(name): str for name in ("a", "b", "c")})
    rendered = to_json_schema(Schema(All(validator, base)))

    assert {key: rendered[key] for key in expected} == expected


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        pytest.param(
            All(EnsureList(), [int]),
            {
                "anyOf": [
                    {"type": "integer"},
                    {"type": "null"},
                    {"type": "array", "items": {"type": "integer"}},
                ],
            },
            id="scalar_and_null_beside_the_list",
        ),
        pytest.param(
            All(EnsureList(), [int], Length(min=1)),
            {
                "anyOf": [
                    {"type": "integer"},
                    {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                ],
            },
            id="a_non_empty_list_takes_no_null",
        ),
        pytest.param(
            All(EnsureList(), [int], Length(min=2)),
            {"type": "array", "items": {"type": "integer"}, "minItems": 2},
            id="no_unwrapped_value_fits",
        ),
        pytest.param(
            All(EnsureList(), [int], Length(max=0)),
            {
                "anyOf": [
                    {"type": "null"},
                    {"type": "array", "items": {"type": "integer"}, "maxItems": 0},
                ],
            },
            id="only_null_fits",
        ),
        pytest.param(
            All(int, EnsureList()),
            {"type": "integer"},
            id="a_trailing_ensure_list_wraps_the_output",
        ),
        pytest.param(
            All(EnsureList(), list),
            {
                "anyOf": [
                    {"allOf": [{"not": {"type": "array"}}, {"not": {"type": "null"}}]},
                    {"type": "null"},
                    {"type": "array"},
                ],
            },
            id="a_list_of_no_particular_thing_rules_out_what_it_must",
        ),
        pytest.param(
            All(EnsureList(), [int, str]),
            {
                "anyOf": [
                    {"anyOf": [{"type": "integer"}, {"type": "string"}]},
                    {"type": "null"},
                    {
                        "type": "array",
                        "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
                    },
                ],
            },
            id="a_union_item_is_read_branch_by_branch",
        ),
        pytest.param(
            All(EnsureList(), [[int], int]),
            {
                "anyOf": [
                    {
                        "allOf": [
                            {
                                "anyOf": [
                                    {"type": "array", "items": {"type": "integer"}},
                                    {"type": "integer"},
                                ],
                            },
                            {"not": {"type": "array"}},
                            {"not": {"type": "null"}},
                        ],
                    },
                    {"type": "null"},
                    {
                        "type": "array",
                        "items": {
                            "anyOf": [
                                {"type": "array", "items": {"type": "integer"}},
                                {"type": "integer"},
                            ],
                        },
                    },
                ],
            },
            id="a_union_item_that_may_be_a_list_rules_it_out",
        ),
        pytest.param(
            All(EnsureList(), [[int]]),
            {
                "anyOf": [
                    {"type": "null"},
                    {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "integer"}},
                    },
                ],
            },
            id="a_list_of_lists_has_no_scalar_form",
        ),
        pytest.param(
            All(EnsureList(), [int], Contains(5)),
            {
                "anyOf": [
                    {"allOf": [{"type": "integer"}, {"const": 5}]},
                    {
                        "type": "array",
                        "items": {"type": "integer"},
                        "contains": {"const": 5},
                    },
                ],
            },
            id="contains_constrains_the_scalar_and_drops_null",
        ),
    ],
)
def test_a_leading_ensure_list_offers_what_it_wraps(
    validator: object, expected: dict[str, object]
) -> None:
    """EnsureList takes a scalar or None, so the document has to say so.

    Offering only the array is narrower than the schema and rejects input it
    accepts. A trailing EnsureList is a different schema: the members before it
    judge the value unwrapped, so only that form is on offer.

    A list is passed through rather than wrapped and None becomes the empty
    list, so the scalar branch rules both out, spelled only where the item does
    not rule them out already. A list of lists has no scalar form at all. Under
    ``contains`` the one-item list has to carry the sought item itself, so the
    scalar branch takes that on and the empty list is no longer allowed.
    """
    assert to_json_schema(Schema(validator)) == expected


def test_a_leading_ensure_list_is_not_a_loss_when_it_renders() -> None:
    """Its meaning is the extra branches, so strict has nothing to report.

    Converting it as an ordinary part would call it unrepresentable and refuse
    a document the codec can in fact produce.
    """
    schema = Schema(All(EnsureList(), [int]))

    assert to_json_schema(schema, strict=True) == {
        "anyOf": [
            {"type": "integer"},
            {"type": "null"},
            {"type": "array", "items": {"type": "integer"}},
        ],
    }


def test_a_custom_serializer_still_owns_a_leading_ensure_list() -> None:
    """An override for that node is the caller's answer, and it is asked once."""
    from probatio import UNSUPPORTED  # noqa: PLC0415

    claimed = EnsureList()
    seen: list[object] = []

    def hook(node: object) -> object:
        seen.append(node)
        return {"type": "string"} if node is claimed else UNSUPPORTED

    rendered = to_json_schema(Schema(All(claimed, [int])), custom_serializer=hook)

    assert rendered == {
        "allOf": [
            {"type": "string"},
            {"type": "array", "items": {"type": "integer"}},
        ],
    }
    assert sum(1 for node in seen if node is claimed) == 1


class _Unhashable:
    """A validator-shaped object with equality and no hash, as a selector is."""

    def __eq__(self, other: object) -> bool:
        return self is other

    __hash__ = None  # type: ignore[assignment]

    def __call__(self, value: Any) -> Any:
        return value


def test_an_unhashable_node_is_simply_not_one_of_the_known_ones() -> None:
    """Asking whether a node is a known one must not hash what cannot be hashed.

    A schema holds whatever its author put there, and an object with ``__eq__``
    and no ``__hash__`` is ordinary; Home Assistant's selectors are all like
    that. Such a value is not one of the known nodes, and saying so is the
    answer rather than a TypeError.
    """
    rendered = to_json_schema(Schema({Required("a"): _Unhashable()}))

    assert rendered["properties"]["a"] == {}


def test_a_scalar_branch_json_schema_can_narrow_is_exact() -> None:
    """JSON Schema spells "not null", so the branch is exact and strict is quiet.

    The same shape on OpenAPI 3.0 has to take one value too many; here it does
    not, and the difference is worth pinning.
    """
    inner = [int]

    def hook(node: object) -> object:
        if node is not inner:
            return UNSUPPORTED
        return {"type": "array", "items": {"nullable": True}}

    rendered = to_json_schema(
        Schema(All(EnsureList(), inner)), strict=True, custom_serializer=hook
    )

    assert rendered["anyOf"][0] == {
        "allOf": [
            {"nullable": True},
            {"not": {"type": "array"}},
            {"not": {"type": "null"}},
        ],
    }


def test_an_unconstrained_ensure_list_loses_nothing() -> None:
    """An open document already accepts everything the wrapping takes."""
    assert to_json_schema(Schema(All(EnsureList())), strict=True) == {}


def test_a_leading_ensure_list_under_a_whole_list_assertion_is_a_loss() -> None:
    """An assertion about the list as a whole is not a rule a branch can carry.

    ``Equal([1])`` pins the list itself, so a scalar branch read off the items
    alone would accept a value the schema rejects.
    """
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(All(EnsureList(), [int], Equal([1])))

    assert to_json_schema(schema) == {}
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True)


def test_a_leading_ensure_list_over_a_counted_contains_is_a_loss() -> None:
    """How many items must match is a sum over the list, not a per-branch rule."""
    from probatio import UNSUPPORTED  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    inner = [int]

    def hook(node: object) -> object:
        if node is not inner:
            return UNSUPPORTED
        return {
            "type": "array",
            "items": {"type": "integer"},
            "contains": {"const": 9},
            "minContains": 0,
        }

    schema = Schema(All(EnsureList(), inner))

    assert to_json_schema(schema, custom_serializer=hook) == {}
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True, custom_serializer=hook)


def test_a_leading_ensure_list_over_an_unreadable_items_is_a_loss() -> None:
    """A hook may render items as something this cannot read, and that is a loss too."""
    from probatio import UNSUPPORTED  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    inner = [int]

    def hook(node: object) -> object:
        return {"type": "array", "items": "anything"} if node is inner else UNSUPPORTED

    schema = Schema(All(EnsureList(), inner))

    assert "anyOf" not in to_json_schema(schema, custom_serializer=hook)
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True, custom_serializer=hook)


def test_a_leading_ensure_list_over_a_sequence_is_a_loss() -> None:
    """Positional items are a shape the branches cannot be read off, so strict says so.

    Bounds that leave no room are a different answer: the array then says
    everything on its own and nothing is lost, so strict stays quiet.
    """
    from probatio.error import SchemaError  # noqa: PLC0415

    unreadable = Schema(All(EnsureList(), ExactSequence([int])))
    assert "anyOf" not in to_json_schema(unreadable)
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(unreadable, strict=True)

    exact = Schema(All(EnsureList(), [int], Length(min=2)))
    assert to_json_schema(exact, strict=True) == {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 2,
    }


def _render_or_refuse(schema: Schema, **options: Any) -> object:
    """Render a schema, or name the error the codec raised instead."""
    try:
        return to_json_schema(schema, **options)
    except SchemaError as exc:
        return f"SchemaError: {exc}"


# Pairs of schemas that accept the same values: ``EnsureList(item)`` against the
# ``All(EnsureList(), [item])`` it stands for.
def _unknown_item(value: object) -> object:
    """Pass anything, as a callable the codec cannot see into."""
    return value


_ENSURE_LIST_TWINS = {
    "type": (
        lambda: Schema(EnsureList(int)),
        lambda: Schema(All(EnsureList(), [int])),
    ),
    "mapping": (
        lambda: Schema(EnsureList({"a": int, Optional("b"): str})),
        lambda: Schema(All(EnsureList(), [{"a": int, Optional("b"): str}])),
    ),
    "nullable_item": (
        lambda: Schema(EnsureList(Maybe(int))),
        lambda: Schema(All(EnsureList(), [Maybe(int)])),
    ),
    "list_item": (
        lambda: Schema(EnsureList([int])),
        lambda: Schema(All(EnsureList(), [[int]])),
    ),
    "open_item": (
        lambda: Schema(EnsureList(_unknown_item)),
        lambda: Schema(All(EnsureList(), [_unknown_item])),
    ),
    "at_the_head": (
        lambda: Schema(All(EnsureList(int), Length(min=1), Unique())),
        lambda: Schema(All(EnsureList(), [int], Length(min=1), Unique())),
    ),
    "dropping_keys_at_the_head": (
        lambda: Schema(All(EnsureList({"a": int}), Length(min=1)), extra=REMOVE_EXTRA),
        lambda: Schema(
            All(EnsureList(), [{"a": int}], Length(min=1)), extra=REMOVE_EXTRA
        ),
    ),
    "in_an_open_mapping": (
        lambda: Schema({"x": EnsureList({"a": int})}, extra=ALLOW_EXTRA),
        lambda: Schema({"x": All(EnsureList(), [{"a": int}])}, extra=ALLOW_EXTRA),
    ),
}


@pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
@pytest.mark.parametrize("name", list(_ENSURE_LIST_TWINS))
def test_ensure_list_with_an_item_renders_as_its_all_twin(
    name: str, *, strict: bool
) -> None:
    """EnsureList(item) renders, and refuses, exactly as All(EnsureList(), [item]).

    Both accept the same values, so the document is the same one, and strict
    reports the same widening for an item with no exact rendering.
    """
    item_form, all_form = _ENSURE_LIST_TWINS[name]

    assert _render_or_refuse(item_form(), strict=strict) == _render_or_refuse(
        all_form(), strict=strict
    )


@pytest.mark.parametrize(
    "node",
    [
        All(int, EnsureList(int), Length(min=1)),
        All(int, EnsureList(), Length(min=1)),
        All(int, EnsureList(), [int], Length(min=1)),
        All(int, All(EnsureList(), [int]), Length(min=1)),
        All(EnsureList(int), EnsureList(), Length(min=1)),
        All(All(int, EnsureList(int)), Length(min=1)),
        All(All(int, EnsureList()), Length(min=1)),
    ],
    ids=repr,
)
def test_the_parts_after_a_later_ensure_list_are_left_out(node: All[Any]) -> None:
    """Parts after an EnsureList that is not first see a list, not the input.

    They have no rendering against the input, so they widen, and strict says so.
    """
    schema = Schema(node)
    document = to_json_schema(schema)

    assert schema(1) == [1]
    jsonschema.Draft202012Validator(document).validate(1)
    with pytest.raises(SchemaError, match="one that makes or thins out a list"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "node",
    [
        All([Remove(int)], Length(max=0)),
        All(EnsureList(), [Remove(int)], Length(max=0)),
        All(EnsureList(Remove(int)), Length(max=0)),
        All(All([Remove(int)]), Length(max=0)),
    ],
    ids=repr,
)
def test_the_parts_after_dropped_items_are_left_out(node: All[Any]) -> None:
    """Parts after a Remove element see the thinned list, not the input.

    They have no rendering against the input, so they widen, and strict says so.
    """
    schema = Schema(node)
    document = to_json_schema(schema)

    assert schema([1]) == []
    jsonschema.Draft202012Validator(document).validate([1])
    with pytest.raises(SchemaError, match="one that makes or thins out a list"):
        to_json_schema(schema, strict=True)


def test_ensure_list_with_an_item_offers_one_item_a_list_or_null() -> None:
    """EnsureList(item) renders the item, a list of items, and null, exactly."""
    assert to_json_schema(Schema(EnsureList(int)), strict=True) == {
        "anyOf": [
            {"type": "integer"},
            {"type": "null"},
            {"type": "array", "items": {"type": "integer"}},
        ],
    }


def test_ensure_list_with_an_open_item_is_refused_by_strict() -> None:
    """An item with no exact rendering widens, and strict says so."""
    schema = Schema(EnsureList(_unknown_item))

    assert to_json_schema(schema)["anyOf"][-1] == {"type": "array", "items": {}}
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True)


def test_ensure_list_with_an_unreadable_item_is_a_loss() -> None:
    """A hook may render the item as something unreadable, and strict says so."""
    item = {"a": int}

    def hook(node: object) -> object:
        return "anything" if node is item else UNSUPPORTED

    schema = Schema(EnsureList(item))

    assert to_json_schema(schema, custom_serializer=hook) == {}
    with pytest.raises(SchemaError, match="a leading EnsureList over this list"):
        to_json_schema(schema, strict=True, custom_serializer=hook)


def test_a_custom_serializer_owns_an_ensure_list_with_an_item() -> None:
    """An override for the node is the caller's answer, and it is asked once."""
    claimed = EnsureList(int)
    seen: list[object] = []

    def hook(node: object) -> object:
        seen.append(node)
        return {"type": "string"} if node is claimed else UNSUPPORTED

    assert to_json_schema(Schema(claimed), custom_serializer=hook) == {"type": "string"}
    assert to_json_schema(
        Schema(All(claimed, Length(min=1))), custom_serializer=hook
    ) == {"minLength": 1, "type": "string"}
    assert sum(1 for node in seen if node is claimed) == 2


def test_ensure_list_with_an_item_scopes_self_to_the_item() -> None:
    """A Self in the item refers to the item, so the item becomes the definition."""
    schema = Schema(EnsureList({"name": str, Optional("children"): [Self]}))
    node = {"$ref": "#/$defs/schema1"}

    assert to_json_schema(schema, strict=True) == {
        "anyOf": [
            {"allOf": [node, {"not": {"type": "array"}}, {"not": {"type": "null"}}]},
            {"type": "null"},
            {"type": "array", "items": node},
        ],
        "$defs": {
            "schema1": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "children": {"type": "array", "items": node},
                },
                "additionalProperties": False,
            },
        },
    }


def test_a_conditional_rule_names_each_key_once() -> None:
    """A ``required`` array holds unique names, so a repeated key is folded."""
    base = Schema({Optional(name): str for name in ("a", "b")})

    rendered = to_json_schema(Schema(All(RequiredWith(["a", "a"], "b", "b"), base)))

    assert rendered["dependentRequired"] == {"a": ["b"]}


def test_one_trigger_collapses_whatever_the_mode() -> None:
    """With a single trigger the two modes say the same thing, so both collapse."""
    base = Schema({Optional(name): str for name in ("a", "b")})

    for mode in ("any", "all"):
        rendered = to_json_schema(
            Schema(All(RequiredWith("a", "b", mode=mode), base)),
        )
        assert rendered["dependentRequired"] == {"a": ["b"]}


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(RequiredIf({"a": object()}, "b"), id="compared_value"),
        pytest.param(RequiredIf({"a": (1, 2)}, "b"), id="value_json_cannot_match"),
        pytest.param(RequiredIf({1: "x"}, "b"), id="condition_key"),
        pytest.param(RequiredWith("a", 1), id="required_key"),
        pytest.param(RequiredWith(1, "b"), id="trigger_key"),
        pytest.param(RequiredWith("a"), id="no_required_keys"),
    ],
)
def test_a_conditional_rule_without_a_json_spelling_still_widens(
    validator: object,
) -> None:
    """A rule with no faithful JSON form is left out of the document.

    That covers a key JSON cannot name, a value it cannot hold, a value whose
    JSON form compares unequal to the original (``(1, 2)`` renders as
    ``[1, 2]``, which the tuple never equals, so emitting it would make the
    document fire where Probatio does not), and a rule requiring no keys at all.
    Widening is the documented default for all of them, and ``strict=True`` is
    what turns it into an error.
    """
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(All(validator, Schema({Optional("a"): str})))
    rendered = to_json_schema(schema)

    assert "anyOf" not in rendered
    assert "dependentRequired" not in rendered
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True)


def test_a_key_presence_rule_on_unnameable_keys_still_widens() -> None:
    """A key that is not a plain string has no spelling here, so strict reports it."""
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(All(AtLeastOne(1, 2), Schema({Optional("a"): str})))

    assert "anyOf" not in to_json_schema(schema)
    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(schema, strict=True)


def test_inclusive_group_keyed_on_an_any_renders_an_implication_per_member() -> None:
    """dependentRequired cannot say "one of those", so the group renders as allOf."""
    result = to_json_schema(Schema(_ANY_GROUP_SCHEMAS["inclusive"]))

    either = {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]}
    assert "dependentRequired" not in result
    assert result["allOf"] == [
        {"anyOf": [{"not": either}, {"required": ["c"]}]},
        {"anyOf": [{"not": {"required": ["c"]}}, either]},
    ]


def test_exclusive_group_keyed_on_an_any_excludes_the_other_members() -> None:
    """The Any key is one member, so its own names never collide with each other."""
    result = to_json_schema(Schema(_ANY_GROUP_SCHEMAS["exclusive"]))

    either = {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]}
    assert result["allOf"] == [
        {"not": {"anyOf": [{"allOf": [either, {"required": ["c"]}]}]}},
    ]


def test_required_exclusive_group_keyed_on_an_any_demands_one_member() -> None:
    """Exactly one member, where either of the Any's names satisfies its own."""
    result = to_json_schema(Schema(_ANY_GROUP_SCHEMAS["exclusive_required"]))

    assert result["allOf"] == [
        {
            "oneOf": [
                {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
                {"required": ["c"]},
            ],
        },
    ]


def test_a_lone_group_member_adds_no_constraint() -> None:
    """A group of one has nothing to be co-dependent with."""
    result = to_json_schema(Schema(_ANY_GROUP_SCHEMAS["inclusive_lone_member"]))
    assert "allOf" not in result
    assert "dependentRequired" not in result


# A name an ``Any`` key lists can belong to another key: the engine matches a
# literal key first whatever the order, so the ``Any`` never sees that name. A
# presence rule written over it would disagree with validation, so none is written.
_CONTESTED_SCHEMAS = {
    "required_any_over_a_literal": {Required(Any("a", "b")): int, "a": int},
    "group_over_a_literal": {
        Inclusive(Any("a", "b"), "g"): int,
        "a": int,
        Inclusive("c", "g"): int,
    },
    "two_any_keys_sharing_a_name": {
        Inclusive(Any("a", "b"), "g"): int,
        Any("b", "c"): int,
        Inclusive("d", "g"): int,
    },
    # A variable key matches by shape, so it can take any name. Whether it gets
    # there first is the engine's business, which the presence rule does not model.
    "a_variable_key_first": {
        str: int,
        Inclusive(Any("a", "b"), "g"): int,
        Inclusive("c", "g"): int,
    },
    "a_variable_key_last": {
        Inclusive(Any("a", "b"), "g"): int,
        Inclusive("c", "g"): int,
        str: int,
    },
    # An Alias accepts its value under any of its names, one of which is "b".
    "an_alias_sharing_a_name": {Required(Any("a", "b")): int, Alias("z", "b"): int},
}


@pytest.mark.parametrize("slots", _CONTESTED_SCHEMAS.values(), ids=_CONTESTED_SCHEMAS)
def test_a_contested_name_never_narrows_the_document(slots: dict) -> None:
    """The document still accepts everything the mapping accepts, constraint or not."""
    schema = Schema(slots)
    validator = jsonschema.Draft202012Validator(to_json_schema(schema))

    names = ["a", "b", "c", "d"]
    for size in range(len(names) + 1):
        for combination in itertools.combinations(names, size):
            value = dict.fromkeys(combination, 1)
            try:
                schema(dict(value))
            except Invalid:
                continue
            # Widening is safe and expected here; rejecting what the mapping takes
            # is not, and is what writing the rule anyway would have caused.
            assert validator.is_valid(value), value


# Something the engine tries before the ``Any`` key and that takes the same names
# with another value: a ``Remove`` always goes first, a marker goes before a bare
# callable, and markers go in the order they are written.
_TRIED_BEFORE_THE_ANY_KEY = {
    "a_remove_of_a_type": {Optional(Any("a", "b")): int, Remove(str): str},
    "a_remove_of_extra": {Optional(Any("a", "b")): int, Remove(Extra): str},
    "a_marker_before_a_bare_key": {Any("a", "b"): int, Optional(All(str)): str},
    "a_marker_written_earlier": {Optional(All(str)): str, Optional(Any("a", "b")): int},
    "a_grouped_key_and_a_remove": {
        Inclusive(Any("a", "b"), "g"): int,
        Inclusive("c", "g"): int,
        Remove(Extra): int,
    },
}


@pytest.mark.parametrize(
    "slots", _TRIED_BEFORE_THE_ANY_KEY.values(), ids=_TRIED_BEFORE_THE_ANY_KEY
)
def test_a_name_another_key_takes_first_never_narrows_the_document(slots: dict) -> None:
    """The value schema of an ``Any`` key is not imposed on a name it never sees."""
    schema = Schema(slots)
    validator = jsonschema.Draft202012Validator(to_json_schema(schema))

    for names in itertools.product([None, 1, "text"], repeat=3):
        value = {
            name: given
            for name, given in zip("abc", names, strict=True)
            if given is not None
        }
        try:
            schema(dict(value))
        except Invalid:
            continue
        assert validator.is_valid(value), value


def test_strict_refuses_a_property_another_key_is_tried_for_first() -> None:
    """Opening the property widens the document, which strict mode refuses."""
    schema = Schema({Optional(Any("a", "b")): int, Remove(str): str})
    with pytest.raises(SchemaError, match="another key is tried for first"):
        to_json_schema(schema, strict=True)


def test_an_any_key_tried_first_keeps_its_value_schema() -> None:
    """A type key is tried after a marker, so the ``Any`` key still owns its names."""
    document = to_json_schema(Schema({str: str, Optional(Any("a", "b")): int}))
    assert document["properties"] == {
        "a": {"type": "integer"},
        "b": {"type": "integer"},
    }


def test_a_removed_key_under_an_open_policy_takes_any_value() -> None:
    """A Remove whose value does not match passes the key on, and the policy keeps it."""
    schema = Schema({Remove("old"): int}, extra=ALLOW_EXTRA)
    assert schema({"old": "text"}) == {"old": "text"}

    document = to_json_schema(schema, strict=True)
    assert document["properties"] == {"old": {}}


def test_a_removed_key_in_a_closed_mapping_keeps_its_value_schema() -> None:
    """With nothing to pass the key on to, a value the Remove rejects is an error."""
    document = to_json_schema(Schema({Remove("old"): int}), strict=True)
    assert document["properties"] == {"old": {"type": "integer"}}


def test_a_removed_key_also_takes_what_a_variable_key_takes() -> None:
    """A value the Remove rejects goes to the variable key, so the property says both."""
    schema = Schema({Remove("old"): int, str: str})
    assert schema({"old": "text"}) == {"old": "text"}

    document = to_json_schema(schema, strict=True)
    assert document["properties"] == {
        "old": {"anyOf": [{"type": "integer"}, {"type": "string"}]}
    }


def test_a_remove_of_names_passes_each_of_them_on() -> None:
    """A Remove around an Any of names is finished the same way, name by name."""
    schema = Schema({Remove(Any("a", "b")): int}, extra=ALLOW_EXTRA)
    assert schema({"a": 1, "b": "text"}) == {"b": "text"}

    assert to_json_schema(schema)["properties"] == {"a": {}, "b": {}}


def test_a_remove_of_names_leaves_a_literal_key_its_property() -> None:
    """A name a literal key declares is that key's, whatever a Remove lists."""
    schema = Schema({"a": str, Remove(Any("a", "b")): int}, extra=ALLOW_EXTRA)
    assert to_json_schema(schema)["properties"] == {"a": {"type": "string"}, "b": {}}


def test_a_key_declared_after_a_remove_of_the_same_name_keeps_its_property() -> None:
    """The later key replaces the Remove, in the engine and so in the document."""
    schema = Schema({Remove("a"): int, Optional("a"): str}, extra=ALLOW_EXTRA)
    assert schema({"a": "text"}) == {"a": "text"}

    assert to_json_schema(schema)["properties"] == {"a": {"type": "string"}}


def test_a_removed_key_an_any_key_also_lists_is_open() -> None:
    """The Any key is one of the keys the Remove passes on to, and takes other values."""
    schema = Schema({Optional(Any("a", "b")): int, Remove("b"): str})
    assert schema({"b": 1}) == {"b": 1}

    assert to_json_schema(schema)["properties"]["b"] == {}
    with pytest.raises(SchemaError, match="a removed key another Any key also lists"):
        to_json_schema(schema, strict=True)


def test_a_remove_of_names_beside_a_variable_key_is_not_its_own_rival() -> None:
    """The names a Remove lists are passed on to the variable key, exactly."""
    schema = Schema({Remove(Any("a", "b")): int, str: str})
    assert to_json_schema(schema, strict=True)["properties"]["a"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}]
    }


def test_the_last_of_two_removes_of_one_name_keeps_its_value_schema() -> None:
    """Two literal keys of one name are no reason to open the property."""
    document = to_json_schema(Schema({Remove("a"): int, Remove("a"): str}), strict=True)
    assert document["properties"] == {"a": {"type": "string"}}


def test_a_removed_key_that_takes_anything_is_left_alone() -> None:
    """An open property loses nothing, so there is no widening to refuse."""
    schema = Schema({Remove("b"): object, Optional(Any("a", "b")): int})
    assert to_json_schema(schema, strict=True)["properties"]["b"] == {}


def test_a_removed_key_a_remove_of_names_also_lists_is_open() -> None:
    """The Remove of names takes what the literal Remove passes on."""
    schema = Schema({Remove("a"): int, Remove(Any("a", "b")): str})
    assert schema({"a": "text"}) == {}

    assert to_json_schema(schema)["properties"]["a"] == {}
    with pytest.raises(SchemaError, match="another Any key also lists"):
        to_json_schema(schema, strict=True)


def test_a_removed_key_beside_a_key_that_cannot_take_it_reports_the_widening() -> None:
    """The union with a key that never matches the name is wider than the mapping."""
    # One value schema for both kept keys, so the union loses no pairing and
    # the removed key is what strict mode weighs.
    removing = {Remove("old"): int, int: float, str: float}
    assert Schema(removing)({"old": 1.5}) == {"old": 1.5}

    document = to_json_schema(Schema(removing))
    assert jsonschema.Draft202012Validator(document).is_valid({"old": 1.5})
    with pytest.raises(SchemaError, match="a variable key that may not take it"):
        to_json_schema(Schema(removing), strict=True)

    # Exactly one branch may match, and a widened branch cannot promise that it
    # does not, so the choice falls back to ``anyOf``.
    exactly_one = Schema(SomeOf([removing, {"old": str}], min_valid=1, max_valid=1))
    assert exactly_one({"old": "text"}) == {"old": "text"}
    choice = to_json_schema(exactly_one)
    assert "oneOf" not in choice
    assert jsonschema.Draft202012Validator(choice).is_valid({"old": "text"})


def test_a_remove_keeps_a_property_of_its_own_under_a_shared_serializer() -> None:
    """A later key of the same name is told apart even when both render one dict."""
    shared = {"type": "integer"}
    schema = Schema({Remove("a"): int, Optional("a"): int}, extra=ALLOW_EXTRA)

    document = to_json_schema(
        schema, custom_serializer=lambda node: shared if node is int else UNSUPPORTED
    )
    assert document["properties"] == {"a": {"type": "integer"}}


def test_a_removed_key_is_exact_when_only_removes_stand_before_an_open_policy() -> None:
    """Whatever the Removes pass on, the open policy keeps: nothing is widened."""
    schema = Schema({Remove("old"): int, Remove(str): str}, extra=ALLOW_EXTRA)
    assert schema({"old": None}) == {"old": None}

    assert to_json_schema(schema, strict=True)["properties"] == {"old": {}}


def test_removes_alone_before_an_open_policy_widen_nothing() -> None:
    """A second Remove of the name passes on too, and the policy keeps the rest."""
    schema = Schema({Remove("a"): int, Remove(Any("a", "b")): str}, extra=ALLOW_EXTRA)
    assert schema({"a": None, "b": None}) == {"a": None, "b": None}

    assert to_json_schema(schema, strict=True)["properties"] == {"a": {}, "b": {}}


def test_a_remove_of_a_type_does_not_close_an_open_mapping() -> None:
    """Remove(str) matches every name and still rejects nothing under ALLOW_EXTRA."""
    schema = Schema({Remove(str): int}, extra=ALLOW_EXTRA)
    assert schema({"dropped": 1, "kept": "text"}) == {"kept": "text"}

    assert to_json_schema(schema, strict=True)["additionalProperties"] is True


def test_a_contested_any_key_writes_no_presence_rule() -> None:
    """A name a literal key also declares carries no at-least-one constraint."""
    result = to_json_schema(Schema(_CONTESTED_SCHEMAS["required_any_over_a_literal"]))
    assert "allOf" not in result
    assert sorted(result["properties"]) == ["a", "b"]


@pytest.mark.parametrize(
    ("slots", "reason"),
    [
        (
            {
                Exclusive(Any("a", "b"), "g"): int,
                "a": int,
                Exclusive("c", "g", required=True): int,
            },
            "contested",
        ),
        (
            {Exclusive(str, "g"): int, Exclusive("c", "g", required=True): int},
            "variable",
        ),
        (
            {
                Inclusive(Any("a", "b"), "g"): int,
                "a": int,
                Inclusive("c", "g"): int,
                Inclusive("d", "g"): int,
            },
            "inclusive",
        ),
    ],
    ids=["contested_exclusive", "variable_exclusive", "contested_inclusive"],
)
def test_a_group_losing_a_member_renders_nothing(slots: dict, reason: str) -> None:
    """A group is all its members or none, so one it cannot write drops the rule."""
    assert reason  # the id carries why the member is unrenderable
    result = to_json_schema(Schema(slots))

    # Rendering the remaining members would demand one of them, rejecting input
    # the mapping accepts through the member that could not be written.
    assert "allOf" not in result
    assert "dependentRequired" not in result


def test_an_empty_group_name_is_still_a_group() -> None:
    """An empty string names a group like any other, so a lost member abandons it."""
    result = to_json_schema(
        Schema(
            {
                Inclusive(Any("a", "b"), ""): int,
                "a": int,
                Inclusive("c", ""): int,
                Inclusive("d", ""): int,
            }
        )
    )
    assert "dependentRequired" not in result
    assert "allOf" not in result


def test_a_non_string_literal_key_contests_nothing() -> None:
    """An int key matches no JSON property name, so it takes none from an Any."""
    result = to_json_schema(Schema({Required(Any("a", "b")): int, 1: int}))
    assert result["allOf"] == [
        {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
    ]


def test_an_alias_contests_its_canonical_name() -> None:
    """A strict Alias still takes its canonical name, then refuses it."""
    result = to_json_schema(
        Schema(
            {
                Required(Any("a", "z")): int,
                Alias("z", "b", accept_canonical=False): int,
            }
        )
    )
    assert "allOf" not in result


def test_extra_never_contests_a_name() -> None:
    """Extra catches only what nothing else matched, so it takes no name first."""
    result = to_json_schema(Schema({Required(Any("a", "b")): int, Extra: object}))
    assert result["allOf"] == [
        {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]},
    ]


@pytest.mark.parametrize(
    "slots",
    [
        _CONTESTED_SCHEMAS["required_any_over_a_literal"],
        _CONTESTED_SCHEMAS["group_over_a_literal"],
        _CONTESTED_SCHEMAS["a_variable_key_first"],
    ],
    ids=["required", "grouped", "variable_key"],
)
def test_strict_refuses_to_drop_a_contested_rule(slots: dict) -> None:
    """Dropping the rule widens the document, which strict mode exists to refuse."""
    from probatio.error import SchemaError  # noqa: PLC0415

    assert to_json_schema(Schema(slots)) is not None
    with pytest.raises(SchemaError, match="another key can also match"):
        to_json_schema(Schema(slots), strict=True)


def test_a_contested_group_member_writes_no_group_rule() -> None:
    """A group member sharing a name with another key adds no object-level rule."""
    result = to_json_schema(Schema(_CONTESTED_SCHEMAS["group_over_a_literal"]))
    assert "allOf" not in result
    assert "dependentRequired" not in result


def test_union_becomes_any_of() -> None:
    """Union accepts any branch, so it exports anyOf like Any."""
    from probatio.validators import Union  # noqa: PLC0415

    assert to_json_schema(Schema(Union(int, str))) == {
        "anyOf": [{"type": "integer"}, {"type": "string"}],
    }


def test_switch_becomes_any_of() -> None:
    """Switch is an alias of Union, so it exports anyOf too."""
    from probatio.validators import Switch  # noqa: PLC0415

    assert to_json_schema(Schema(Switch(int, str))) == {
        "anyOf": [{"type": "integer"}, {"type": "string"}],
    }


def test_some_of_exactly_one_becomes_one_of() -> None:
    """SomeOf(min=max=1) is exactly-one, which exports as oneOf."""
    from probatio.validators import SomeOf  # noqa: PLC0415

    schema = SomeOf([int, str], min_valid=1, max_valid=1)
    assert to_json_schema(Schema(schema)) == {
        "oneOf": [{"type": "integer"}, {"type": "string"}],
    }


def test_some_of_at_least_one_becomes_any_of() -> None:
    """SomeOf(min=1, max=count) is at-least-one, which exports as anyOf."""
    from probatio.validators import SomeOf  # noqa: PLC0415

    schema = SomeOf([int, str], min_valid=1, max_valid=2)
    assert to_json_schema(Schema(schema)) == {
        "anyOf": [{"type": "integer"}, {"type": "string"}],
    }


def test_some_of_all_becomes_all_of() -> None:
    """SomeOf(min=max=count) requires every branch, which exports as allOf."""
    from probatio.validators import SomeOf  # noqa: PLC0415

    schema = SomeOf([int, Range(min=0)], min_valid=2, max_valid=2)
    assert to_json_schema(Schema(schema)) == {
        "allOf": [{"type": "integer"}, {"type": "number", "minimum": 0}],
    }


def test_some_of_uncommon_count_widens_to_open() -> None:
    """A SomeOf count JSON Schema cannot express widens to an open schema."""
    from probatio.validators import SomeOf  # noqa: PLC0415

    schema = SomeOf([int, str, float], min_valid=2, max_valid=2)
    assert to_json_schema(Schema(schema)) == {}


def test_msg_unwraps_to_its_validator() -> None:
    """Msg only swaps the error message, so it exports the wrapped validator's shape."""
    from probatio.validators import Msg  # noqa: PLC0415

    assert to_json_schema(Schema(Msg(int, "nope"))) == {"type": "integer"}


def test_enum_class_becomes_enum_of_values() -> None:
    """An Enum class exports an enum of its member values (the wire form)."""
    from enum import Enum  # noqa: PLC0415

    class Color(Enum):
        RED = "red"
        BLUE = "blue"

    assert to_json_schema(Schema(Color)) == {"enum": ["red", "blue"]}


def test_duration_exports_format_duration() -> None:
    """Duration and AsTimedelta export the standard format: duration."""
    from probatio.validators import AsTimedelta, Duration  # noqa: PLC0415

    assert to_json_schema(Schema(Duration())) == {
        "type": "string",
        "format": "duration",
    }
    assert to_json_schema(Schema(AsTimedelta())) == {
        "type": "string",
        "format": "duration",
    }


def test_non_empty_exports_one_branch_per_sized_type() -> None:
    """NonEmpty takes a non-empty string, list or dict, as ``Length(min=1)`` does."""
    from probatio.validators import NonEmpty  # noqa: PLC0415

    assert to_json_schema(Schema(NonEmpty()), strict=True) == {
        "anyOf": [
            {"type": "string", "minLength": 1},
            {"type": "array", "minItems": 1},
            {"type": "object", "minProperties": 1},
        ]
    }
    assert to_json_schema(Schema(All([int], NonEmpty())), strict=True) == {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 1,
    }


def test_default_to_exports_a_default() -> None:
    """DefaultTo carries only its default value into the schema."""
    from probatio.validators import DefaultTo  # noqa: PLC0415

    assert to_json_schema(Schema(DefaultTo(5))) == {"default": 5}


def test_default_to_exports_a_callable_default() -> None:
    """A callable default is called, so the annotation carries the value it makes."""
    from probatio.validators import DefaultTo  # noqa: PLC0415

    assert to_json_schema(Schema(DefaultTo(list))) == {"default": []}


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        pytest.param(All(str, DefaultTo(5)), {"type": "string"}, id="after"),
        pytest.param(All(DefaultTo(5), str), {"type": "string"}, id="before"),
        pytest.param(
            Maybe(All(str, DefaultTo(5))),
            {"anyOf": [{"type": "null"}, {"type": "string"}]},
            id="maybe",
        ),
        pytest.param(All(int, DefaultTo(True)), {"type": "integer"}, id="bool"),
        pytest.param(All(int, DefaultTo(2.5)), {"type": "integer"}, id="fraction"),
        pytest.param(All(str, DefaultTo(dict)), {"type": "string"}, id="object"),
        pytest.param(
            All(DefaultTo(5), int), {"default": 5, "type": "integer"}, id="fits"
        ),
        pytest.param(
            All(float, DefaultTo(5)), {"type": "number", "default": 5}, id="number"
        ),
        pytest.param(
            All(list, DefaultTo(list)), {"type": "array", "default": []}, id="array"
        ),
    ],
)
def test_an_all_drops_a_default_its_type_turns_away(
    validator: object, expected: dict[str, object]
) -> None:
    """A merged ``default`` of another JSON type than ``type`` can never apply."""
    assert to_json_schema(Schema(validator)) == expected


def test_strict_raises_on_an_unrepresentable_validator() -> None:
    """strict=True refuses a construct that would silently widen to an open schema."""
    from probatio.error import SchemaError  # noqa: PLC0415

    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(Schema(str.strip), strict=True)


def test_strict_raises_on_an_unrepresentable_enum_member() -> None:
    """strict=True refuses an enum member with no JSON form."""
    from probatio.error import SchemaError  # noqa: PLC0415

    with pytest.raises(SchemaError, match="no JSON form"):
        to_json_schema(Schema(In([b"raw"])), strict=True)


def test_strict_allows_a_faithfully_open_schema() -> None:
    """strict=True does not raise for object, which is faithfully an open schema."""
    assert to_json_schema(Schema(object), strict=True) == {}


def test_non_strict_still_widens_by_default() -> None:
    """Without strict, an unrepresentable construct still widens to an open schema."""
    assert to_json_schema(Schema(str.strip)) == {}


def test_custom_serializer_overrides_a_node() -> None:
    """custom_serializer replaces a node's rendering when it returns a dict."""
    from probatio.codecs import UNSUPPORTED  # noqa: PLC0415

    def custom(node: object) -> object:
        if node is str.strip:
            return {"type": "string", "x-trimmed": True}
        return UNSUPPORTED

    result = to_json_schema(Schema({"a": str.strip}), custom_serializer=custom)
    assert result["properties"]["a"] == {"type": "string", "x-trimmed": True}


def test_custom_serializer_defers_with_unsupported() -> None:
    """A custom_serializer that returns UNSUPPORTED falls back to the default."""
    from probatio.codecs import UNSUPPORTED  # noqa: PLC0415

    def custom(_node: object) -> object:
        return UNSUPPORTED

    assert to_json_schema(Schema(int), custom_serializer=custom) == {"type": "integer"}


def test_coerce_with_a_non_type_target_widens() -> None:
    """A Coerce whose target is a callable, not a type, has no shape and widens."""
    assert to_json_schema(Schema(Coerce(str.upper))) == {}


def test_strict_raises_on_a_coerce_with_a_non_type_target() -> None:
    """strict=True refuses a Coerce with a non-type target rather than widening."""
    from probatio.error import SchemaError  # noqa: PLC0415

    with pytest.raises(SchemaError, match="non-type target"):
        to_json_schema(Schema(Coerce(str.upper)), strict=True)


def test_type_key_emits_no_property_names() -> None:
    """A plain str key accepts every JSON key, so it adds no propertyNames noise."""
    assert "propertyNames" not in to_json_schema(Schema({str: int}))


def test_restrictive_key_validator_becomes_property_names() -> None:
    """A key validator is a real constraint; dropping it would widen the schema."""
    encoded = to_json_schema(Schema({In(["a", "b"]): str}))
    assert encoded["propertyNames"] == {"enum": ["a", "b"]}


def test_several_restrictive_key_validators_merge_into_any_of() -> None:
    """The engine accepts a key matching any variable key, so they merge as anyOf."""
    encoded = to_json_schema(Schema({In(["a"]): str, Match(r"^x"): int}))
    assert encoded["propertyNames"] == {
        "anyOf": [{"enum": ["a"]}, {"type": "string", "pattern": "^x"}],
    }


def test_one_open_key_validator_drops_property_names() -> None:
    """A str key alongside a restrictive one accepts everything, so nothing is emitted."""
    assert "propertyNames" not in to_json_schema(Schema({In(["a"]): str, str: int}))


def test_property_names_is_dropped_beside_a_declared_property() -> None:
    """Emitting it there would narrow: JSON Schema applies it to declared names too.

    A probatio literal key is matched ahead of the variable keys and never sees
    them, so ``{In(["a"]): str, "x": int}`` accepts ``{"x": 1}``. A document
    carrying propertyNames would reject it, which is a narrowing; dropping the
    keyword widens instead.
    """
    encoded = to_json_schema(Schema({In(["a"]): str, "x": int}))
    assert "propertyNames" not in encoded
    assert encoded["properties"] == {"x": {"type": "integer"}}


def test_coercing_key_validator_emits_no_property_names() -> None:
    """A key rendering as a non-string type would reject every JSON property name."""
    encoded = to_json_schema(Schema({Coerce(int): str}))
    assert "propertyNames" not in encoded


def test_non_string_enum_key_emits_no_property_names() -> None:
    """An enum key of non-strings cannot match a property name, so it is dropped."""
    assert "propertyNames" not in to_json_schema(Schema({In([1, 2]): str}))


def test_non_string_const_key_emits_no_property_names() -> None:
    """A const key of a non-string cannot match a property name either."""
    assert "propertyNames" not in to_json_schema(Schema({Equal(1): str}))


def test_string_const_key_becomes_property_names() -> None:
    """A const key of a string does match a property name, so it is emitted."""
    assert to_json_schema(Schema({Equal("a"): str}))["propertyNames"] == {"const": "a"}


def test_strict_refuses_a_key_validator_beside_a_declared_property() -> None:
    """Dropping the key constraint widens, and strict mode exists to refuse that."""
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({In(["a"]): str, "x": int})
    assert "propertyNames" not in to_json_schema(schema)
    with pytest.raises(SchemaError, match="key validator"):
        to_json_schema(schema, strict=True)


def test_strict_refuses_a_key_validator_that_cannot_match_a_name() -> None:
    """A coercing key has no property-name form, so strict mode refuses the drop."""
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({Coerce(int): str})
    assert "propertyNames" not in to_json_schema(schema)
    with pytest.raises(SchemaError, match="key validator"):
        to_json_schema(schema, strict=True)


def test_strict_still_allows_an_open_string_key() -> None:
    """A plain str key constrains nothing, so there is no constraint to refuse."""
    assert "propertyNames" not in to_json_schema(Schema({str: int}), strict=True)


def test_conjunction_key_needs_every_branch_to_match_a_name() -> None:
    """allOf holds every branch at once, so one string branch is not enough.

    ``All(str, Coerce(int))`` accepts the key "1" by coercing it, and renders as an
    ``allOf`` of a string and an integer. Emitting that as propertyNames would
    describe a key nothing can be, rejecting every object the mapping accepts.
    """
    encoded = to_json_schema(Schema({All(str, Coerce(int)): str}))
    assert "propertyNames" not in encoded


def test_union_key_needs_only_one_branch_to_match_a_name() -> None:
    """anyOf is satisfied by a single branch, so one string branch is enough."""
    encoded = to_json_schema(Schema({Any(In(["a"]), In(["b"])): str}))
    assert encoded["propertyNames"] == {"anyOf": [{"enum": ["a"]}, {"enum": ["b"]}]}


def test_open_mapping_with_a_partial_key_renders_open() -> None:
    """A name the key misses falls through to the policy and may take any value."""
    encoded = to_json_schema(Schema({int: int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] is True


def test_open_mapping_with_a_str_key_keeps_its_value_schema() -> None:
    """A str key covers every property name, so the policy never comes into play."""
    encoded = to_json_schema(Schema({str: int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_open_mapping_emits_no_property_names() -> None:
    """An open mapping accepts a key the validator rejects, so it cannot constrain."""
    assert "propertyNames" not in to_json_schema(
        Schema({In(["a"]): int}, extra=ALLOW_EXTRA)
    )


def test_one_universal_key_covers_every_name_for_an_open_mapping() -> None:
    """A str key beside a partial one still catches every name, so values stand."""
    encoded = to_json_schema(Schema({str: int, int: str}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}]
    }


def test_unrepresentable_key_is_not_mistaken_for_a_universal_one() -> None:
    """A key with no JSON Schema form renders {} exactly as ``object`` does.

    So the rendering cannot answer whether the key covers every property name,
    and reading it as universal would keep a value schema the extra policy makes
    wrong: this mapping accepts ``{"b": None}`` through ALLOW_EXTRA.
    """

    from probatio import Invalid  # noqa: PLC0415

    def only_a(value: object) -> object:
        if value != "a":
            message = "only the key 'a'"
            raise Invalid(message)
        return value

    encoded = to_json_schema(Schema({only_a: int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] is True


def test_extra_marker_key_is_universal() -> None:
    """Extra catches every unmatched key, so its value schema covers them all."""
    encoded = to_json_schema(Schema({Extra: int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_strict_refuses_a_key_validator_on_an_open_mapping() -> None:
    """An open mapping cannot constrain its keys, and strict refuses the drop."""
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({In(["a"]): int}, extra=ALLOW_EXTRA)
    assert "propertyNames" not in to_json_schema(schema)
    # Both the key constraint and the value schema are dropped here; the value
    # side is reported first, and either is a correct refusal.
    with pytest.raises(SchemaError, match="open mapping"):
        to_json_schema(schema, strict=True)


def test_transparent_wrapper_key_is_still_universal() -> None:
    """Msg only swaps the error message, so Msg(str, ...) matches every name."""
    from probatio import Msg  # noqa: PLC0415

    encoded = to_json_schema(Schema({Msg(str, "key"): int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_a_schema_wrapped_key_is_still_universal() -> None:
    """Schema only compiles what it wraps, so Schema(str) matches every name.

    A bare Schema cannot be a mapping key (it is unhashable), but one inside a
    Msg can, which is the route that reaches this.
    """
    from probatio import Msg  # noqa: PLC0415

    encoded = to_json_schema(Schema({Msg(Schema(str), "key"): int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_strict_refuses_a_dropped_value_schema_on_an_open_mapping() -> None:
    """A key that renders vacuous is still partial, and its values are dropped.

    ``All(object)`` matches every name but is not universal by identity, so the
    key schema reports nothing and only this path can report the value drop.
    """
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({All(object): int}, extra=ALLOW_EXTRA)
    assert to_json_schema(schema)["additionalProperties"] is True
    with pytest.raises(SchemaError, match="value schema"):
        to_json_schema(schema, strict=True)


def test_strict_allows_a_drop_that_loses_nothing() -> None:
    """An accept-anything value is what additionalProperties true already says."""
    schema = Schema({All(object): object}, extra=ALLOW_EXTRA)
    assert to_json_schema(schema, strict=True)["additionalProperties"] is True


def test_a_wrapper_subclass_is_not_assumed_transparent() -> None:
    """A subclass can override __call__ to match far less than what it wraps.

    Unwrapping it would call the key universal and keep a value schema that
    rejects the keys the extra policy lets through.
    """
    from probatio import Invalid, Msg  # noqa: PLC0415

    class OnlyA(Msg):
        def __call__(self, value: object) -> object:
            if value != "a":
                message = "only the key 'a'"
                raise Invalid(message)
            return value

    encoded = to_json_schema(Schema({OnlyA(str, "only a"): int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] is True


def test_strict_allows_a_universal_key_with_no_leaf_rendering() -> None:
    """Extra has no leaf form, but the mapping renders exactly as its values."""
    encoded = to_json_schema(Schema({Extra: int}), strict=True)
    assert encoded["additionalProperties"] == {"type": "integer"}


def _document_accepts(schema: Schema, value: object) -> bool:
    """Whether the document ``to_json_schema`` emits for the schema accepts the value."""
    return jsonschema.Draft202012Validator(to_json_schema(schema)).is_valid(value)


@pytest.mark.parametrize(
    ("validator", "accepted"),
    [
        pytest.param(In(["A"], fold_case=True), "a", id="fold_case"),
        pytest.param(In(["a b"], space="_"), "a_b", id="space"),
        pytest.param(In(["A B"], fold_case=True, space="_"), "a b", id="both"),
    ],
)
def test_in_with_normalizing_options_accepts_the_spellings_it_normalizes(
    validator: In, accepted: str
) -> None:
    """An In that folds case or spacing widens to a string instead of an enum."""
    schema = Schema(validator)

    assert schema(accepted) is not None
    assert to_json_schema(schema) == {"type": "string"}
    assert _document_accepts(schema, accepted)


def test_in_with_normalizing_options_and_mixed_members_widens_to_open() -> None:
    """A non-string member keeps the widening from claiming a type for every member."""
    schema = Schema(In(["A", 1, None], fold_case=True))

    assert to_json_schema(schema) == {}
    for value in ("a", 1, None):
        assert _document_accepts(schema, value)


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(In(["A"], fold_case=True), id="fold_case"),
        pytest.param(In(["a b"], space="_"), id="space"),
        pytest.param(In(["A", 1], fold_case=True), id="mixed"),
    ],
)
def test_strict_refuses_an_in_with_normalizing_options(validator: In) -> None:
    """strict=True refuses the widening an In with normalizing options needs."""
    with pytest.raises(SchemaError, match="normalizes the case or spacing"):
        to_json_schema(Schema(validator), strict=True)


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        pytest.param(
            In([1, 2], fold_case=True), {"enum": [1, 2]}, id="numbers_fold_case"
        ),
        pytest.param(In([None], space=" "), {"enum": [None]}, id="null_space"),
        pytest.param(In(["A"], fold_case=False, space=None), {"enum": ["A"]}, id="off"),
    ],
)
def test_in_whose_options_cannot_matter_keeps_the_exact_enum(
    validator: In, expected: dict[str, object]
) -> None:
    """Options only act on strings, so an In without any renders an exact enum."""
    assert to_json_schema(Schema(validator), strict=True) == expected


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param({"k": In(["A"], fold_case=True)}, id="mapping_value"),
        pytest.param(All(str, In(["A"], fold_case=True)), id="all"),
        pytest.param(Any(In(["A"], fold_case=True), int), id="any"),
        pytest.param(Maybe(In(["A"], fold_case=True)), id="maybe"),
        pytest.param([In(["A"], fold_case=True)], id="sequence"),
    ],
)
def test_in_with_normalizing_options_widens_on_every_route(schema: object) -> None:
    """Wherever the In sits, the document accepts the folded spelling."""
    document = to_json_schema(Schema(schema))

    assert "enum" not in json.dumps(document)
    with pytest.raises(SchemaError):
        to_json_schema(Schema(schema), strict=True)


def test_in_with_normalizing_options_as_a_mapping_key_adds_no_key_constraint() -> None:
    """A folded In key renders no ``propertyNames``, so ``"a"`` still passes."""
    schema = Schema({In(["A"], fold_case=True): int})

    assert "propertyNames" not in to_json_schema(schema)
    assert _document_accepts(schema, {"a": 1})
    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)


def test_not_in_stays_a_not_over_an_exact_enum() -> None:
    """NotIn has no normalizing options, so it keeps its exact ``not`` enum."""
    assert to_json_schema(Schema(NotIn(["A"])), strict=True) == {"not": {"enum": ["A"]}}


@pytest.mark.parametrize(
    ("flags", "accepted"),
    [
        pytest.param(re.IGNORECASE, "A", id="ignorecase"),
        pytest.param(re.DOTALL, "a\nb", id="dotall"),
        pytest.param(re.MULTILINE, "a\nb", id="multiline"),
        pytest.param(re.VERBOSE, "ab", id="verbose"),
    ],
)
def test_match_drops_a_pattern_whose_flags_change_what_it_matches(
    flags: int, accepted: str
) -> None:
    """A flag ECMA-262 has no plain spelling for drops the pattern."""
    sources = {
        re.IGNORECASE: "a",
        re.DOTALL: "a.b",
        re.MULTILINE: "a$",
        re.VERBOSE: "a b",
    }
    schema = Schema(Match(re.compile(sources[flags], flags)))

    assert schema(accepted) == accepted
    assert to_json_schema(schema) == {"type": "string"}
    assert _document_accepts(schema, accepted)


@pytest.mark.parametrize(
    ("source", "flags"),
    [
        pytest.param(r"\s", 0, id="space"),
        pytest.param(r"\S", 0, id="non_space"),
        pytest.param(r"[^a\s]", 0, id="negated_class"),
        pytest.param(r"[a\S]", 0, id="non_space_in_a_class"),
        pytest.param(r"[ a\S]", 0, id="space_and_non_space_in_a_class"),
        pytest.param(r"[a-z-\s]", 0, id="literal_hyphen_after_a_range"),
        pytest.param(r"[\0\S11]", 0, id="octal_escape_before_non_space"),
        pytest.param("[\\S\u0663-\u0665]", 0, id="unicode_digit_after_non_space"),
        pytest.param(r"[a-z-\S]", 0, id="literal_hyphen_before_non_space"),
        pytest.param(r"[^a\S]", 0, id="non_space_in_a_negated_class"),
        pytest.param(r"\s", re.ASCII, id="ascii_space"),
        pytest.param(r"\S", re.ASCII, id="ascii_non_space"),
    ],
)
def test_match_spells_out_its_whitespace_exactly(source: str, flags: int) -> None:
    r"""Python's ``\s`` goes as the list of what it matches, read alike by ECMA."""
    pattern = re.compile(source, flags)

    rendered = to_json_schema(Schema(Match(pattern)), strict=True)["pattern"]

    ecma = compile_ecma_pattern(rendered)
    for point in range(0x10000):
        character = chr(point)
        assert bool(ecma.search(character)) == bool(pattern.match(character)), hex(
            point
        )


def test_match_drops_a_narrowed_pattern_with_a_backreference() -> None:
    r"""A lookahead capture repeated by ``\1`` can turn ECMA's narrower ``\w`` wider."""
    schema = Schema(Match(r"^(?=(\w+))\1\u00e9$"))

    # ECMA's \w stops at "a", so the lookahead takes "a" and "\u00e9" follows;
    # Python's takes "a\u00e9" whole, and the "\u00e9" after it is missing.
    with pytest.raises(Invalid):
        schema("a\u00e9")
    assert to_json_schema(schema) == {"type": "string"}
    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)


def test_match_ascii_non_boundary_on_the_empty_string() -> None:
    r"""An ASCII ``\B`` reads as ECMA's only where Python's takes ``""`` too (3.14)."""
    pattern = re.compile(r"\B", re.ASCII)

    document = to_json_schema(Schema(Match(pattern)))

    assert ("pattern" in document) == bool(pattern.match(""))


def test_match_keeps_an_ascii_pattern_that_reads_no_whitespace() -> None:
    r"""ASCII mode agrees with ECMA for ``\w``, so the pattern is kept."""
    assert to_json_schema(Schema(Match(re.compile(r"\w+", re.ASCII)))) == {
        "type": "string",
        "pattern": r"^(?:\w+)",
    }


def test_match_keeps_a_pattern_with_only_the_default_unicode_flag() -> None:
    """Every str pattern carries re.UNICODE, which does not count as a flag."""
    assert to_json_schema(Schema(Match(re.compile("a", re.UNICODE)))) == {
        "type": "string",
        "pattern": "^(?:a)",
    }
    assert to_json_schema(Schema(Match(re.compile("a")))) == {
        "type": "string",
        "pattern": "^(?:a)",
    }


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(r"^\d+$", id="digit"),
        pytest.param(r"^\w+$", id="word"),
        pytest.param(r"^[\d_]+$", id="digit_in_a_class"),
        pytest.param(r"^[^\D]+$", id="non_digit_in_a_negated_class"),
        pytest.param(r"^a.b", id="dot"),
        pytest.param(r"^(?!(?!\d))", id="doubly_negated_lookahead"),
    ],
)
def test_match_keeps_a_pattern_ecma_reads_narrower(source: str) -> None:
    r"""ECMA's ASCII ``\d`` turns ``"٣"`` away, a named narrowing strict mode lets be."""
    assert to_json_schema(Schema(Match(source)), strict=True) == {
        "type": "string",
        "pattern": source,
    }


@pytest.mark.parametrize(
    ("source", "rejected"),
    [
        pytest.param(r"^\D+$", "\N{ARABIC-INDIC DIGIT THREE}", id="non_digit"),
        pytest.param(r"^\W+$", "\N{LATIN SMALL LETTER E WITH ACUTE}", id="non_word"),
        pytest.param(r"^[^\d]+$", "\N{ARABIC-INDIC DIGIT THREE}", id="negated_class"),
        pytest.param(r"^(?!\d)", "\N{ARABIC-INDIC DIGIT THREE}", id="lookahead"),
        pytest.param(r"^a\b", "a\N{ARABIC-INDIC DIGIT THREE}", id="boundary"),
        pytest.param(r"^a\B", "a", id="non_boundary"),
    ],
)
def test_match_drops_a_pattern_ecma_reads_wider(source: str, rejected: str) -> None:
    r"""ECMA's ``\D`` takes ``"٣"``, which ``Match`` rejects: dropped and reported."""
    schema = Schema(Match(source))

    with pytest.raises(Invalid):
        schema(rejected)
    assert to_json_schema(schema) == {"type": "string"}
    with pytest.raises(SchemaError, match="pattern"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(r"^[\b]$", id="backspace_in_a_class"),
        pytest.param(r"^\\D$", id="escaped_backslash"),
        pytest.param(r"^[\w\W]", id="anything_class"),
        pytest.param(r"^[^\d\Da]", id="nothing_class"),
    ],
)
def test_match_keeps_a_pattern_ecma_reads_the_same(source: str) -> None:
    r"""``[\b]`` is a backspace in both dialects, ``[\w\W]`` anything in both."""
    assert to_json_schema(Schema(Match(source)), strict=True) == {
        "type": "string",
        "pattern": source,
    }


@pytest.mark.parametrize("source", [r"^\d\D\w\W\b$", r"^a\B"])
def test_match_keeps_an_ascii_pattern_with_word_and_digit_escapes(source: str) -> None:
    r"""Under ``re.ASCII`` Python reads ``\d``, ``\w`` and ``\b`` the way ECMA does."""
    schema = Schema(Match(re.compile(source, re.ASCII)))

    assert to_json_schema(schema, strict=True) == {"type": "string", "pattern": source}


def test_an_exactly_one_some_of_over_an_ascii_digit_pattern_falls_back() -> None:
    r"""ECMA's ``\d`` misses ``"٣"``, so ``oneOf`` would count one match, not two."""
    schema = Schema(SomeOf([Match(r"^\d+$"), str], min_valid=1, max_valid=1))

    with pytest.raises(Invalid):
        schema("\N{ARABIC-INDIC DIGIT THREE}")
    assert to_json_schema(schema) == {
        "anyOf": [{"type": "string", "pattern": r"^\d+$"}, {"type": "string"}]
    }
    with pytest.raises(SchemaError, match="exactly-one SomeOf"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("branches", "value"),
    [
        pytest.param([Url(), FqdnUrl()], "http://localhost", id="url"),
        pytest.param([Email(), str], "abc", id="email"),
        pytest.param([Datetime(), str], "abc", id="datetime"),
        pytest.param([Datetime("%Y"), str], "abc", id="custom_datetime"),
        pytest.param([Date(), str], "abc", id="date"),
        pytest.param([IPv4Address(), str], "abc", id="ipv4"),
        pytest.param([UUID(), str], "abc", id="uuid"),
        pytest.param([Base64(), str], "!", id="base64"),
    ],
)
def test_an_exactly_one_some_of_over_a_format_falls_back(
    branches: list[object], value: str
) -> None:
    """A ``format`` is an annotation, so ``oneOf`` would see two branches match."""
    schema = Schema(SomeOf(branches, min_valid=1, max_valid=1))
    document = to_json_schema(schema)

    schema(value)
    assert "oneOf" not in document
    assert jsonschema.Draft202012Validator(document).is_valid(value)


def test_a_decoded_format_under_one_of_falls_back() -> None:
    """A decoded ``format`` re-renders wider than its validator, as a built one does."""
    schema = from_json_schema(
        {"oneOf": [{"type": "string", "format": "date-time"}, {"type": "string"}]}
    )

    schema("abc")
    assert to_json_schema(schema) == {
        "anyOf": [{"type": "string", "format": "date-time"}, {"type": "string"}]
    }


def test_a_decoded_not_over_a_format_opens() -> None:
    """Negating an unasserted ``format`` would turn away what the validator takes."""
    schema = from_json_schema({"not": {"type": "string", "format": "date-time"}})

    schema("abc")
    assert to_json_schema(schema) == {}


def test_a_not_over_an_ascii_digit_pattern_opens() -> None:
    r"""A ``not`` around ``\d`` would take ``"٣"``, which the schema rejects."""
    schema = Schema(_Not(Match(r"^\d+$")))

    assert to_json_schema(schema) == {}
    with pytest.raises(SchemaError, match="not whose subschema"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "match",
    [
        pytest.param(Match(re.compile("a", re.IGNORECASE)), id="flags"),
        pytest.param(Match("(?P<n>a)"), id="python_only"),
        pytest.param(Match(b"a"), id="bytes"),
        pytest.param(Match(r"\\*+"), id="possessive_after_a_literal_backslash"),
        pytest.param(Match("^[])]a|b"), id="class_opening_with_a_bracket"),
        pytest.param(Match("[^]a]"), id="negated_class_opening_with_a_bracket"),
        pytest.param(Match(r"\\[]a]"), id="class_after_a_literal_backslash"),
    ],
)
def test_match_dropping_its_pattern_is_refused_in_strict(match: Match) -> None:
    """A dropped pattern leaves a wider document, which strict refuses."""
    schema = Schema(match)

    assert to_json_schema(schema) == {"type": "string"}
    with pytest.raises(SchemaError, match="pattern"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("^a|b", "^(?:^a|b)", id="anchor_on_one_alternative"),
        pytest.param("^(a|b)", "^(a|b)", id="alternation_in_a_group"),
        pytest.param("^[|]b", "^[|]b", id="bar_in_a_class"),
        pytest.param(r"^a\|b", r"^a\|b", id="escaped_bar"),
        pytest.param("^[a]|b", "^(?:^[a]|b)", id="bar_after_a_class"),
    ],
)
def test_match_anchors_every_top_level_alternative(source: str, expected: str) -> None:
    """A leading ``^`` anchors one alternative, so a top-level ``|`` gets the wrapper."""
    schema = Schema(Match(source))
    document = to_json_schema(schema, strict=True)

    assert document == {"type": "string", "pattern": expected}
    with pytest.raises(Invalid):
        schema("xb")
    assert not _document_accepts(schema, "xb")


@pytest.mark.parametrize(
    "source",
    [pytest.param(r"\[]", id="escaped_bracket"), pytest.param("[a]", id="class")],
)
def test_match_keeps_a_bracket_that_opens_no_empty_class(source: str) -> None:
    """Only a class that opens with ``]`` reads differently in ECMA-262."""
    assert "pattern" in to_json_schema(Schema(Match(source)), strict=True)


def test_match_with_flags_as_a_mapping_key_adds_no_key_constraint() -> None:
    """A flagged Match key renders no ``propertyNames`` that would reject ``"A"``."""
    schema = Schema({Match(re.compile("a", re.IGNORECASE)): int})

    assert _document_accepts(schema, {"A": 1})


def test_in_reads_an_iterator_container_once() -> None:
    """An ``In`` over an iterator still lists its members when an option is set."""
    document = to_json_schema(Schema(In(iter([1, 2]), fold_case=True)))

    assert document == {"enum": [1, 2]}


@pytest.mark.parametrize(
    ("container", "expected"),
    [
        pytest.param([(1, 2)], {}, id="tuple_only"),
        pytest.param([2, (1, 2)], {"not": {"enum": [2]}}, id="tuple_beside_int"),
        pytest.param([dt.date(2020, 1, 1)], {}, id="date"),
        pytest.param([[(1, 2)]], {}, id="tuple_nested_in_list"),
    ],
)
def test_not_in_leaves_out_a_member_no_json_value_equals(
    container: list[object], expected: dict[str, object]
) -> None:
    """A member whose JSON form differs from it is not excluded by the document."""
    document = to_json_schema(Schema(NotIn(container)))

    assert document == expected
    # The validator accepts the JSON form of the member, so the document must too.
    rendered = json.loads(json.dumps(container[-1], default=str))
    assert Schema(NotIn(container))(rendered) == rendered
    jsonschema.validate(rendered, document)


class _Level(enum.Enum):
    """An enum whose value Python equates with ``True``."""

    ON = 1


@pytest.mark.parametrize(
    ("container", "expected", "rejected"),
    [
        pytest.param([1], [1, True], [1, 1.0, True], id="one"),
        pytest.param([0.0], [0.0, False], [0, 0.0, False], id="zero_float"),
        pytest.param([True], [True, 1], [True, 1, 1.0], id="true"),
        pytest.param([False], [False, 0], [False, 0, 0.0], id="false"),
        pytest.param([1, True], [1, True], [1, True], id="both_listed"),
        pytest.param([2, "a"], [2, "a"], [2, "a"], id="no_twin"),
    ],
)
def test_not_in_excludes_what_python_equates_across_types(
    container: list[object], expected: list[object], rejected: list[object]
) -> None:
    """``NotIn([1])`` rejects ``True``, so the document excludes ``true`` as well."""
    schema = Schema(NotIn(container))
    document = to_json_schema(schema, strict=True)

    assert document == {"not": {"enum": expected}}
    for value in rejected:
        with pytest.raises(Invalid):
            schema(value)
        assert not jsonschema.Draft202012Validator(document).is_valid(value)


def test_not_in_reports_a_container_member_it_cannot_expand() -> None:
    """``NotIn([[1]])`` also rejects ``[True]``, which the document lets through."""
    schema = Schema(NotIn([[1]]))
    document = to_json_schema(schema)

    assert document == {"not": {"enum": [[1]]}}
    with pytest.raises(Invalid):
        schema([True])
    assert jsonschema.Draft202012Validator(document).is_valid([True])
    with pytest.raises(SchemaError, match="NotIn member holding a value Python"):
        to_json_schema(schema, strict=True)


def test_in_keeps_its_enum_where_python_equates_across_types() -> None:
    """``In([1])`` takes ``True`` too, a narrowing the document is allowed."""
    assert to_json_schema(Schema(In([1])), strict=True) == {"enum": [1]}


@pytest.mark.parametrize(
    ("validator", "other", "value"),
    [
        pytest.param(In([1]), bool, True, id="in"),
        pytest.param(Equal(True), int, 1, id="equal"),
        pytest.param(1, bool, True, id="literal_value"),
        pytest.param(In([[1]]), list, [True], id="container"),
    ],
)
def test_exactly_one_over_a_branch_equal_across_types_is_any_of(
    validator: object, other: type, value: object
) -> None:
    """A value both branches take in Python matches one in JSON, so no ``oneOf``."""
    schema = Schema(SomeOf([validator, other], min_valid=1, max_valid=1))
    document = to_json_schema(schema)

    # Both branches take the value, so the schema rejects it. A ``oneOf`` would
    # see one match and accept it, silently.
    with pytest.raises(Invalid):
        schema(value)
    assert "oneOf" not in document
    jsonschema.Draft202012Validator.check_schema(document)
    with pytest.raises(SchemaError, match="exactly-one SomeOf"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(Literal(0), id="literal"),
        pytest.param(_Level, id="enum_type"),
        pytest.param(Equal([0]), id="nested"),
    ],
)
def test_every_equality_rendering_keeps_an_exactly_one_out(validator: object) -> None:
    """Each validator that compares with ``==`` turns an exactly-one into ``anyOf``."""
    schema = Schema(SomeOf([validator, bool], min_valid=1, max_valid=1))

    assert "oneOf" not in to_json_schema(schema)


def test_exactly_one_over_branches_without_a_twin_stays_one_of() -> None:
    """Strings equal no value of another type, so ``oneOf`` stays exact."""
    schema = Schema(SomeOf([In(["a"]), bool], min_valid=1, max_valid=1))

    assert to_json_schema(schema, strict=True) == {
        "oneOf": [{"enum": ["a"]}, {"type": "boolean"}]
    }


class _Switch(enum.Enum):
    """A plain enum whose member value Python equates with ``True``."""

    ON = 1


class _LooseText(str):
    """A string that also equals ``True``."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        return other is True or str.__eq__(self, other)

    __hash__ = str.__hash__


@pytest.mark.parametrize(
    "container",
    [
        pytest.param(_Switch, id="enum-class-by-value"),
        pytest.param([_LooseText("a")], id="str-with-own-equality"),
    ],
)
def test_exactly_one_over_an_in_that_may_take_true_is_any_of(container: object) -> None:
    """``True in _Switch`` holds by value, and a string may equal ``True``: no ``oneOf``."""
    schema = Schema(SomeOf([In(container), bool], min_valid=1, max_valid=1))

    with pytest.raises(Invalid):
        schema(True)
    for encode in (to_json_schema, to_openapi):
        assert "oneOf" not in encode(schema)
        with pytest.raises(SchemaError):
            encode(schema, strict=True)


def test_exactly_one_over_a_str_enum_stays_one_of() -> None:
    """A ``StrEnum`` compares like its plain text, so ``oneOf`` stays exact."""

    class Mode(enum.StrEnum):
        """A string enum."""

        AUTO = "auto"

    schema = Schema(SomeOf([In(Mode), bool], min_valid=1, max_valid=1))

    assert "oneOf" in to_json_schema(schema, strict=True)


def test_exactly_one_over_a_number_with_its_own_equality_is_any_of() -> None:
    """A number class with its own ``__eq__`` may equal anything, so ``oneOf`` goes."""

    class Loose(int):
        """An int that equals every other value."""

        def __eq__(self, other: object) -> bool:
            return True

        __hash__ = int.__hash__

    schema = Schema(SomeOf([In([Loose(5)]), str], min_valid=1, max_valid=1))

    assert "anyOf" in to_json_schema(schema)


def test_a_reused_schema_reports_its_cross_type_narrowing_again() -> None:
    """A second use of a hoisted schema still keeps a ``oneOf`` around it out."""
    element = Schema({Optional("n"): [Self], Optional("v"): In([1])})
    schema = Schema({"a": element, "k": SomeOf([element, {"v": bool}], 1, 1)})
    document = to_json_schema(schema)

    value = {"v": True}
    with pytest.raises(Invalid):
        schema({"k": value})
    assert "oneOf" not in document["properties"]["k"]


def test_a_not_over_an_equality_across_types_opens() -> None:
    """A decoded ``not`` around ``In([1])`` would let ``true`` through, so it opens."""
    schema = Schema(_Not(In([1])))

    assert to_json_schema(schema) == {}
    with pytest.raises(SchemaError, match="not whose subschema"):
        to_json_schema(schema, strict=True)


def test_a_max_contains_over_an_equality_across_types_is_left_out() -> None:
    """A counted ``contains`` of ``In([1])`` counts ``true`` too, so no maximum."""
    schema = Schema(_ContainsCount(In([1]), 1, 1))

    assert to_json_schema(schema) == {"contains": {"enum": [1]}}


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(Unique(), id="bare"),
        pytest.param(All(Unique(), Length(min=1)), id="no_items"),
        pytest.param(All([Any(int, bool)], Unique()), id="mixed_items"),
        pytest.param(All([list], Unique()), id="array_items"),
        pytest.param(All(Unique(), Any(int, str), Any(str, bool)), id="conflict"),
    ],
)
def test_unique_over_items_python_compares_differently_is_reported(
    schema: object,
) -> None:
    """``Unique`` counts ``1`` and ``true`` as one item, which ``uniqueItems`` does not."""
    document = to_json_schema(Schema(schema))

    assert "uniqueItems" in json.dumps(document)
    with pytest.raises(SchemaError, match="item comparison of a Unique"):
        to_json_schema(Schema(schema), strict=True)


def test_unique_without_items_accepts_what_the_schema_rejects() -> None:
    """``[1, true]`` is two items in JSON and one in a Python set."""
    schema = Schema(Unique())

    with pytest.raises(Invalid):
        schema([1, True])
    assert _document_accepts(schema, [1, True])


class _FloatsAsTwo(Decimal):
    """A ``Decimal`` whose own ``__float__`` says something else."""

    def __float__(self) -> float:
        return 2.0


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(In([Decimal("0.1")]), id="decimal-fraction"),
        pytest.param(In([Decimal(9007199254740993)]), id="past-2-to-the-53"),
    ],
)
def test_a_decimal_a_float_only_rounds_to_is_reported(validator: object) -> None:
    """Rendered as its nearest float, the member would match what Python rejects."""
    for encode in (to_json_schema, to_openapi):
        with pytest.raises(SchemaError):
            encode(Schema(validator), strict=True)


def test_a_decimal_renders_through_the_builtin_conversion() -> None:
    """A subclass's own ``__float__`` does not change the number excluded."""
    schema = Schema(NotIn([_FloatsAsTwo(1)]))

    for encode in (to_json_schema, to_openapi):
        document = encode(schema, strict=True)
        reference = jsonschema.Draft202012Validator(document)
        assert not reference.is_valid(1)
        assert reference.is_valid(2)


def test_unique_over_float_items_is_reported() -> None:
    """``[float]`` turns integers into floats, and past 2**53 two become one."""
    schema = Schema(All([float], Unique()))
    distinct_in_json = [2**53, 2**53 + 1]

    assert not _accepts(schema, distinct_in_json)
    assert jsonschema.Draft202012Validator(to_json_schema(schema)).is_valid(
        distinct_in_json
    )
    for encode in (to_json_schema, to_openapi):
        with pytest.raises(SchemaError):
            encode(schema, strict=True)


@pytest.mark.parametrize("item", [str, int, bool, type(None), None])
def test_unique_over_items_of_one_scalar_type_is_exact(item: object) -> None:
    """Items of one scalar JSON type never mix a boolean with a number."""
    document = to_json_schema(Schema(All([item], Unique())), strict=True)

    assert document["uniqueItems"] is True


class _UnhashableInt(int):
    """An int with the builtin equality and no hash."""

    __hash__ = None  # type: ignore[assignment]


def _lowered(value: list[str]) -> list[str]:
    """Lowercase every item of a list."""
    return [item.lower() for item in value]


class _Rewrap(All):
    """An ``All`` with its own ``__call__``: what it hands on is unknown."""

    def __call__(self, value: object) -> object:
        return value


class _LooseDecimal(Decimal):
    """A Decimal that equals every other value."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = Decimal.__hash__


class _FalsyInt(int):
    """An int whose truth disagrees with its value."""

    def __bool__(self) -> bool:
        return False


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([1, True], id="one_and_true"),
        pytest.param([0, False, 1, True], id="both_pairs"),
        pytest.param([1.0, True], id="float_and_true"),
    ],
)
def test_exactly_one_over_an_in_that_lists_its_twins_stays_one_of(
    members: list[object],
) -> None:
    """``true`` matches both branches in JSON too, so ``oneOf`` stays exact."""
    schema = Schema(SomeOf([In(members), bool], min_valid=1, max_valid=1))
    document = to_json_schema(schema, strict=True)

    assert list(document) == ["oneOf"]
    with pytest.raises(Invalid):
        schema(True)
    assert not jsonschema.Draft202012Validator(document).is_valid(True)


class _Values(list[object]):
    """A list subclass that keeps the builtin equality."""


class _Mapping(dict[str, object]):
    """A dict subclass that keeps the builtin equality."""


class _AnyMapping(dict[str, object]):
    """A dict that equals every other value."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = None  # type: ignore[assignment]


class _AnyList(list[object]):
    """A list that equals every other value."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = None  # type: ignore[assignment]


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        pytest.param(Equal(_Values([1])), [True], id="list_subclass"),
        pytest.param(In([_Values([0])]), [False], id="list_subclass_in"),
        pytest.param(Equal(_Mapping(a=1)), {"a": True}, id="dict_subclass"),
        pytest.param(Equal(_AnyList()), [], id="own_equality"),
        pytest.param(Equal(_AnyMapping()), {}, id="own_dict_equality"),
    ],
)
def test_exactly_one_over_a_container_subclass_is_any_of(
    validator: object, value: object
) -> None:
    """A list or dict subclass compares as one, so its twins keep ``oneOf`` out."""
    other = list if isinstance(value, list) else dict
    schema = Schema(SomeOf([validator, other], min_valid=1, max_valid=1))
    document = to_json_schema(schema)

    with pytest.raises(Invalid):
        schema(value)
    assert "oneOf" not in document
    with pytest.raises(SchemaError, match="exactly-one SomeOf"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("validator", "other", "value"),
    [
        pytest.param(In([Decimal(1)]), bool, True, id="decimal"),
        pytest.param(In([[Decimal(0)]]), list, [False], id="nested_decimal"),
    ],
)
def test_exactly_one_over_a_decimal_twin_is_any_of(
    validator: object, other: type, value: object
) -> None:
    """``Decimal("1") == True``, so a Decimal member keeps ``oneOf`` out too."""
    schema = Schema(SomeOf([validator, other], min_valid=1, max_valid=1))

    with pytest.raises(Invalid):
        schema(value)
    assert "oneOf" not in to_json_schema(schema)
    with pytest.raises(SchemaError, match="exactly-one SomeOf"):
        to_json_schema(schema, strict=True)


def test_exactly_one_over_a_decimal_without_a_twin_stays_one_of() -> None:
    """``Decimal("2")`` equals no boolean."""
    schema = Schema(SomeOf([In([Decimal(2)]), bool], min_valid=1, max_valid=1))

    assert list(to_json_schema(schema, strict=True)) == ["oneOf"]


@pytest.mark.parametrize(
    ("container", "expected", "rejected"),
    [
        pytest.param([Decimal(1)], [1.0, True], [1, True], id="decimal_one"),
        pytest.param([Decimal(2)], [2.0], [2], id="decimal_two"),
        pytest.param([_UnhashableInt(2)], [2], [2], id="unhashable"),
        pytest.param([_FalsyInt(1)], [1, True], [1, True], id="falsy_one"),
    ],
)
def test_not_in_excludes_the_twins_of_any_number_class(
    container: list[object], expected: list[object], rejected: list[object]
) -> None:
    """A Decimal or an int subclass gets its twin by value, not by hash or truth."""
    schema = Schema(NotIn(container))
    document = to_json_schema(schema, strict=True)

    assert document == {"not": {"enum": expected}}
    for value in rejected:
        with pytest.raises(Invalid):
            schema(value)
        assert not jsonschema.Draft202012Validator(document).is_valid(value)


def test_not_in_still_leaves_out_a_decimal_its_float_does_not_hold() -> None:
    """``Decimal("0.1")`` is not the float ``0.1`` a JSON value parses to."""
    schema = Schema(NotIn([Decimal("0.1")]))

    assert schema(0.1) == 0.1
    assert to_json_schema(schema) == {}
    with pytest.raises(SchemaError, match="NotIn member"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "member",
    [
        pytest.param(Decimal("sNaN"), id="signalling_nan"),
        pytest.param(Decimal("Infinity"), id="infinity"),
        pytest.param(Decimal("1e400"), id="beyond_a_float"),
        pytest.param(_LooseDecimal(1), id="own_equality"),
    ],
)
def test_not_in_leaves_out_a_decimal_no_json_number_equals(member: Decimal) -> None:
    """A Decimal with no finite float form is left out, without comparing it."""
    assert to_json_schema(Schema(NotIn([member, "a"]))) == {"not": {"enum": ["a"]}}


def test_exactly_one_over_a_decimal_with_its_own_equality_is_any_of() -> None:
    """A Decimal class with its own ``__eq__`` may equal anything."""
    schema = Schema(SomeOf([In([_LooseDecimal(5)]), str], min_valid=1, max_valid=1))

    assert "oneOf" not in to_json_schema(schema)


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(All([str], All(Unique())), id="unique_nested"),
        pytest.param(All(All([str]), Unique()), id="items_nested"),
        pytest.param(All(All(Length(min=1), [bool]), All(Unique())), id="both_nested"),
        pytest.param(All([str], All(All(Unique()))), id="twice_nested"),
        pytest.param(All(Length(min=1), [str], Unique()), id="pure_check_first"),
        pytest.param(All(list, [int], Unique()), id="list_type_first"),
        pytest.param(All([str], All(Unique(), msg="duplicate")), id="with_msg"),
    ],
)
def test_unique_sees_items_across_a_nested_all(schema: object) -> None:
    """A nested ``All`` is the same pipeline, so it judges ``Unique`` as the flat one."""
    document = to_json_schema(Schema(schema), strict=True)

    assert document["uniqueItems"] is True


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(All(All(Unique())), id="no_items"),
        pytest.param(All([Any(int, bool)], All(Unique())), id="mixed_items"),
        pytest.param(All(All(Unique()), [str]), id="items_checked_after"),
        pytest.param(All([Lower], Unique()), id="converting_item"),
        pytest.param(All([Coerce(int)], Unique()), id="coerced_item"),
        pytest.param(All([str], [Lower], Unique()), id="converter_between"),
        pytest.param(All([str], All([Lower]), Unique()), id="converter_nested"),
        pytest.param([All(Unique())], id="no_enclosing_all"),
        pytest.param(SomeOf([All(Unique()), str], min_valid=1), id="in_a_some_of"),
    ],
)
def test_unique_without_items_beside_it_is_still_reported(schema: object) -> None:
    """A ``Unique`` that no enclosing ``All`` clears keeps its report."""
    with pytest.raises(SchemaError, match="item comparison of a Unique"):
        to_json_schema(Schema(schema), strict=True)


def test_unique_after_an_item_converter_is_reported_with_a_witness() -> None:
    """``[Lower]`` renders as strings, yet makes ``"A"`` and ``"a"`` duplicates."""
    schema = Schema(All([Lower], Unique()))
    document = to_json_schema(schema)

    with pytest.raises(Invalid):
        schema(["A", "a"])
    assert jsonschema.Draft202012Validator(document).is_valid(["A", "a"])


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(All([str], _lowered, Unique()), id="callable_between"),
        pytest.param(All([str], All(_Rewrap()), Unique()), id="own_call_nested"),
    ],
)
def test_unique_after_an_unrenderable_part_is_reported(
    schema: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A part nobody can render may hand on anything, ``Unique`` reports its own."""
    reasons: list[str] = []
    monkeypatch.setattr(encoder_module, "_imprecise", reasons.append)

    to_json_schema(Schema(schema))

    assert UNIQUE_REASON in reasons


def test_unique_with_a_custom_serializer_is_reported() -> None:
    """A hook may render the item type its own way, so the items are not known."""
    with pytest.raises(SchemaError, match="item comparison of a Unique"):
        to_json_schema(
            Schema(All([str], Unique())),
            strict=True,
            custom_serializer=lambda _node: UNSUPPORTED,
        )


def test_a_nested_all_a_custom_serializer_claims_stays_in_place() -> None:
    """The hook is asked once about the nested ``All``, and its answer is kept."""
    inner = All(Unique())
    asked: list[object] = []

    def hook(node: object) -> object:
        asked.append(node)
        return {"type": "array", "custom": True} if node is inner else UNSUPPORTED

    document = to_json_schema(Schema(All([str], inner)), custom_serializer=hook)

    assert document["custom"] is True
    assert asked.count(inner) == 1


def test_strict_refuses_a_not_in_member_no_json_value_equals() -> None:
    """Leaving a member out of the ``not`` widens, which strict mode reports."""
    with pytest.raises(SchemaError, match="NotIn member"):
        to_json_schema(Schema(NotIn([(1, 2)])), strict=True)


@pytest.mark.parametrize(
    "widened",
    [
        pytest.param(In(["A"], fold_case=True), id="in_with_fold_case"),
        pytest.param(Match(re.compile("a", re.IGNORECASE)), id="match_with_flag"),
        pytest.param(Match("(?P<name>a)"), id="match_with_python_only_syntax"),
    ],
)
def test_exactly_one_with_a_widened_branch_renders_as_any_of(widened: object) -> None:
    """A branch that renders wider must not make ``oneOf`` reject a valid value."""
    schema = Schema(SomeOf([widened, In(["b"])], min_valid=1, max_valid=1))
    document = to_json_schema(schema)

    assert "oneOf" not in document
    assert len(document["anyOf"]) == 2
    # Only the second validator accepts "b", yet both rendered branches match it.
    assert schema("b") == "b"
    jsonschema.validate("b", document)


def test_exactly_one_with_exact_branches_stays_one_of() -> None:
    """Branches that render exactly keep the exact ``oneOf``."""
    document = to_json_schema(
        Schema(SomeOf([In(["a"]), In(["b"])], min_valid=1, max_valid=1))
    )

    assert document == {"oneOf": [{"enum": ["a"]}, {"enum": ["b"]}]}


def test_exactly_one_of_a_single_widened_branch_stays_one_of() -> None:
    """One branch cannot overlap another, so its ``oneOf`` is kept."""
    document = to_json_schema(
        Schema(SomeOf([In(["A"], fold_case=True)], min_valid=1, max_valid=1))
    )

    assert document == {"oneOf": [{"type": "string"}]}


class _IdentityInt(int):
    """An int that only equals itself, so no JSON number ever equals it."""

    __hash__ = int.__hash__

    def __eq__(self, other: object) -> bool:
        """Compare by identity."""
        return self is other


class _RaisingInt(int):
    """An int whose comparison raises."""

    __hash__ = int.__hash__

    def __eq__(self, other: object) -> bool:
        """Refuse to be compared."""
        message = "not comparable"
        raise ValueError(message)


@pytest.mark.parametrize(
    "member",
    [
        pytest.param(_IdentityInt(1), id="identity_equality"),
        pytest.param(_RaisingInt(1), id="raising_equality"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param({1: 2}, id="dict_with_a_non_string_key"),
    ],
)
def test_not_in_leaves_out_a_member_that_does_not_compare_like_json(
    member: object,
) -> None:
    """A member with its own idea of equality is left out without being compared."""
    assert to_json_schema(Schema(NotIn([member]))) == {}
    assert to_openapi(Schema(NotIn([member]))) == {}


def test_not_in_keeps_a_str_enum_member() -> None:
    """A ``StrEnum`` member compares like its string value, so it stays excluded."""

    class Mode(enum.StrEnum):
        """A string enum."""

        AUTO = "auto"

    document = to_json_schema(Schema(NotIn([Mode.AUTO, [1, {"a": [2]}]])))

    assert json.loads(json.dumps(document)) == {
        "not": {"enum": ["auto", [1, {"a": [2]}]]}
    }


def _accepts(schema: Schema, value: object) -> bool:
    """Whether the probatio schema accepts the value."""
    try:
        schema(value)
    except Invalid:
        return False
    return True


def _document_validates(document: dict[str, object], value: object) -> bool:
    """Whether a JSON Schema document accepts the value."""
    return jsonschema.Draft202012Validator(document).is_valid(value)


_RENAMED_VALUES = [
    {},
    {"old": 1},
    {"old": "x"},
    {"new": 1},
    {"new": "anything"},
    {"new": None},
    {"old": 1, "new": "x"},
    {"other": 1},
]


@pytest.mark.parametrize("value", _RENAMED_VALUES)
def test_an_alias_without_canonical_lets_the_canonical_name_through(
    value: object,
) -> None:
    """The engine drops the canonical name unvalidated, so the document accepts it."""
    schema = Schema({Alias("new", "old", accept_canonical=False): int})
    document = to_json_schema(schema)

    assert _document_validates(document, value) is _accepts(schema, value)


def test_an_alias_without_canonical_renders_the_canonical_name_open() -> None:
    """The canonical name is an open property: any value, and never required."""
    document = to_json_schema(
        Schema({Alias("new", "old", accept_canonical=False, required=True): int})
    )

    assert document["properties"] == {"old": {"type": "integer"}, "new": {}}
    assert document["allOf"] == [{"anyOf": [{"required": ["old"]}]}]
    assert "required" not in document


@pytest.mark.parametrize("value", _RENAMED_VALUES)
def test_a_required_alias_without_canonical_still_demands_an_alias(
    value: object,
) -> None:
    """The canonical name never satisfies a required alias, in the document or the schema."""
    schema = Schema({Alias("new", "old", accept_canonical=False, required=True): int})
    document = to_json_schema(schema)

    assert _document_validates(document, value) is _accepts(schema, value)


@pytest.mark.parametrize("value", _RENAMED_VALUES)
def test_an_alias_without_canonical_and_a_default_agrees(value: object) -> None:
    """A default fills the key, and the canonical name is still let through."""
    schema = Schema({Alias("new", "old", accept_canonical=False, default=5): int})

    assert _document_validates(to_json_schema(schema), value) is _accepts(schema, value)


@pytest.mark.parametrize("extra", [ALLOW_EXTRA, REMOVE_EXTRA])
def test_an_alias_without_canonical_under_an_open_mapping(extra: int) -> None:
    """An open mapping keeps the canonical name open, not typed by the alias."""
    schema = Schema({Alias("new", "old", accept_canonical=False): int}, extra=extra)
    document = to_json_schema(schema)

    assert document["properties"]["new"] == {}
    assert document["additionalProperties"] is True
    assert _document_validates(document, {"new": "x"}) is _accepts(schema, {"new": "x"})


def test_several_aliases_without_canonical_each_let_their_name_through() -> None:
    """Each alias claims its own canonical name, and a plain alias keeps its own."""
    schema = Schema(
        {
            Alias("a", "x", accept_canonical=False): int,
            Alias("b", "y", "z", accept_canonical=False): str,
            Alias("c", "w"): str,
        }
    )
    document = to_json_schema(schema)

    assert document["properties"]["a"] == {}
    assert document["properties"]["b"] == {}
    assert document["properties"]["c"] == {"type": "string"}
    for value in ({"a": "q", "b": 1}, {"x": 1, "z": "s"}, {"c": 1}, {"x": "no"}):
        assert _document_validates(document, value) is _accepts(schema, value)


def test_an_alias_without_canonical_is_exact_in_nested_positions() -> None:
    """A nested mapping, a sequence element and a combinator branch agree as well."""
    alias_mapping = {Alias("new", "old", accept_canonical=False): int}
    schemas = [
        Schema({"k": alias_mapping}),
        Schema([alias_mapping]),
        Schema(All(alias_mapping, dict)),
        Schema(Maybe(alias_mapping)),
    ]
    values = [{"k": {"new": "x"}}, [{"new": "x"}], {"new": 1}, None, {"old": "x"}]

    for schema in schemas:
        document = to_json_schema(schema, strict=True)
        for value in values:
            assert _document_validates(document, value) is _accepts(schema, value)


def test_an_alias_without_canonical_is_not_a_widening() -> None:
    """Letting the canonical name through says what the schema says, so strict allows it."""
    schema = Schema({Alias("new", "old", accept_canonical=False): int})

    assert to_json_schema(schema, strict=True)["properties"]["new"] == {}


def test_an_alias_with_the_canonical_accepted_keeps_its_typed_property() -> None:
    """The default Alias accepts its canonical name, so it keeps the value schema."""
    document = to_json_schema(Schema({Alias("new", "old"): int}))

    assert document["properties"] == {
        "new": {"type": "integer"},
        "old": {"type": "integer"},
    }


def test_an_alias_listing_its_canonical_name_keeps_the_typed_property() -> None:
    """An alias that names the canonical itself accepts it, so nothing is let through."""
    document = to_json_schema(
        Schema({Alias("new", "new", "old", accept_canonical=False): int})
    )

    assert document["properties"]["new"] == {"type": "integer"}


_NESTED_SELF = Schema({"a": Schema({Optional("n"): [Self]})})
_NESTED_SELF_VALUES = [
    {"a": {"n": [{"n": []}]}},
    {"a": {"n": [{"a": {}}]}},
    {"a": {"n": []}},
    {"a": {}},
    {},
]
_REFERENCE = {"$ref": "#/$defs/schema1"}


def _nested_values(keys: tuple[str, ...]) -> list[object]:
    """Build values three levels deep: chains of mappings, lists and pairs over the keys."""
    values: list[object] = [None, "s", 1, {}, []]
    for _ in range(3):
        values = [
            *values,
            *({key: value} for key in keys for value in values),
            *([value] for value in values),
            *([value, 1] for value in values),
            *([1, value] for value in values),
        ]
    return values


def _scope() -> dict[object, object]:
    """Build a scope body with a Self in a mapping value, under an ``Any``."""
    return {Optional("n"): Any(int, Self)}


def test_the_motivating_case_hoists_the_recursive_element() -> None:
    """A Self bound to a nested Schema is one definition, referenced where it stands."""
    element = Schema(Any(Match(r"^str$"), {str: Self}))
    config = Schema({"name": str, "schema": {str: element}})

    assert to_json_schema(config, strict=True) == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": _REFERENCE,
            },
        },
        "additionalProperties": False,
        "$defs": {
            "schema1": {
                "anyOf": [
                    {"type": "string", "pattern": "^str$"},
                    {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": _REFERENCE,
                    },
                ]
            }
        },
    }


def test_a_self_inside_a_nested_schema_refers_to_its_definition() -> None:
    """The nested schema renders in place as a reference to what its Self refers to."""
    document = to_json_schema(_NESTED_SELF)

    assert document["properties"]["a"] == _REFERENCE
    assert document["$defs"] == {
        "schema1": {
            "type": "object",
            "properties": {"n": {"type": "array", "items": _REFERENCE}},
            "additionalProperties": False,
        }
    }


def test_a_self_inside_a_nested_schema_is_fine_in_strict_mode() -> None:
    """The definition is exact, so there is nothing for strict mode to refuse."""
    assert to_json_schema(_NESTED_SELF, strict=True) == to_json_schema(_NESTED_SELF)


@pytest.mark.parametrize("value", _NESTED_SELF_VALUES)
def test_a_self_inside_a_nested_schema_agrees_with_the_schema(value: object) -> None:
    """The document accepts what the schema accepts and rejects what it rejects."""
    assert _document_validates(to_json_schema(_NESTED_SELF), value) is _accepts(
        _NESTED_SELF, value
    )


def test_a_scope_without_a_self_stays_inline() -> None:
    """Nothing is hoisted for a nested Schema nobody refers to, so there is no ``$defs``."""
    document = to_json_schema(Schema({"a": Schema({"n": int})}))

    assert document["properties"]["a"] == {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "additionalProperties": False,
    }
    assert "$defs" not in document


_HOISTED_SCHEMAS = {
    "mapping_value": Schema({Optional("a"): Schema(_scope())}),
    "sequence_element": Schema({Optional("a"): [Schema(_scope())]}),
    "any": Schema({Optional("a"): Any(Schema(_scope()), int)}),
    "all": Schema({Optional("a"): All(Schema(_scope()), dict)}),
    "some_of": Schema({Optional("a"): SomeOf([Schema(_scope()), str], 1, 1)}),
    "extra_allowed": Schema({Optional("a"): Schema(_scope(), extra=ALLOW_EXTRA)}),
    "extra_removed": Schema({Optional("a"): Schema(_scope(), extra=REMOVE_EXTRA)}),
    "required": Schema({Optional("a"): Schema({"n": Any(int, Self)}, required=True)}),
    "maybe": Schema({Optional("a"): Maybe(_scope())}),
    "msg": Schema({Optional("a"): Msg(_scope(), "message")}),
    "exact_sequence_position": Schema({Optional("a"): ExactSequence([_scope(), int])}),
    "root_maybe": Schema(Maybe(_scope())),
    "two_levels": Schema(
        {
            Optional("a"): Schema(
                {
                    Optional("n"): Any(int, Self),
                    Optional("i"): Schema(_scope()),
                }
            )
        }
    ),
    "root_beside_nested": Schema(
        {Optional("a"): Schema(_scope()), Optional("n"): Any(int, Self)}
    ),
}


@pytest.mark.parametrize(
    "schema", _HOISTED_SCHEMAS.values(), ids=list(_HOISTED_SCHEMAS)
)
def test_a_hoisted_self_document_agrees_with_the_schema_on_nested_values(
    schema: Schema,
) -> None:
    """Valid and invalid values up to three levels deep get the same verdict."""
    document = to_json_schema(schema, strict=True)
    jsonschema.Draft202012Validator.check_schema(document)
    validator = jsonschema.Draft202012Validator(document)

    verdicts = []
    for value in _nested_values(("a", "n", "i")):
        expected = _accepts(schema, value)
        assert validator.is_valid(value) is expected, value
        verdicts.append(expected)

    assert "$defs" in document
    assert verdicts.count(True) >= 3
    assert verdicts.count(False) >= 3


def test_a_maybe_hoists_what_its_self_refers_to_without_null() -> None:
    """A Self inside a Maybe is the wrapped schema alone, null stays beside the reference."""
    schema = Schema({"k": Maybe({Optional("n"): Any(int, Self)})})
    properties = to_json_schema(schema)["properties"]

    assert properties["k"] == {"anyOf": [{"type": "null"}, _REFERENCE]}
    assert _accepts(schema, {"k": None})
    assert not _accepts(schema, {"k": {"n": None}})
    assert not _document_validates(to_json_schema(schema), {"k": {"n": None}})


def test_a_msg_hoists_the_wrapped_schema() -> None:
    """A Self inside a Msg is the wrapped schema, and the Msg renders as the reference."""
    document = to_json_schema(Schema({"k": Msg(_scope(), "message")}))

    assert document["properties"]["k"] == _REFERENCE
    assert document["$defs"]["schema1"]["properties"]["n"]["anyOf"][1] == _REFERENCE


def test_every_position_of_an_exact_sequence_is_a_scope_of_its_own() -> None:
    """A Self refers to its own position, never to a neighbour."""
    schema = Schema(
        {
            "k": ExactSequence(
                [
                    {Optional("x"): Any(int, Self)},
                    {Optional("y"): Any(int, Self)},
                ]
            )
        }
    )
    document = to_json_schema(schema, strict=True)

    assert document["properties"]["k"]["prefixItems"] == [
        {"$ref": "#/$defs/schema1"},
        {"$ref": "#/$defs/schema2"},
    ]
    assert document["$defs"]["schema1"]["properties"]["x"]["anyOf"][1] == {
        "$ref": "#/$defs/schema1"
    }
    assert document["$defs"]["schema2"]["properties"]["y"]["anyOf"][1] == {
        "$ref": "#/$defs/schema2"
    }
    for value in (
        {"k": [{"x": {"x": 1}}, {"y": {"y": 1}}]},
        {"k": [{"x": {"y": 1}}, {"y": 1}]},
        {"k": [{"x": 1}, {"y": {"x": 1}}]},
        {"k": [{"x": 1}, {"y": 1}]},
    ):
        assert _document_validates(document, value) is _accepts(schema, value)


def test_a_self_binds_to_the_innermost_scope_only() -> None:
    """Two levels give two definitions, and the inner one is not inside the outer's reach."""
    inner = Schema({Optional("n"): Any(int, Self)})
    outer = Schema({Optional("i"): inner, Optional("o"): Any(int, Self)})
    document = to_json_schema(Schema({"a": outer}), strict=True)

    assert document["properties"]["a"] == {"$ref": "#/$defs/schema2"}
    assert document["$defs"]["schema1"]["properties"]["n"]["anyOf"][1] == {
        "$ref": "#/$defs/schema1"
    }
    assert document["$defs"]["schema2"]["properties"] == {
        "i": {"$ref": "#/$defs/schema1"},
        "o": {"anyOf": [{"type": "integer"}, {"$ref": "#/$defs/schema2"}]},
    }


def test_several_selfs_in_one_scope_share_its_definition() -> None:
    """Each Self bound to the same scope is the same reference, under one name."""
    scope = Schema({Optional("a"): Any(int, Self), Optional("b"): [Self]})
    document = to_json_schema(Schema({"k": scope}), strict=True)
    properties = document["$defs"]["schema1"]["properties"]

    assert list(document["$defs"]) == ["schema1"]
    assert properties["a"]["anyOf"][1] == _REFERENCE
    assert properties["b"]["items"] == _REFERENCE


def test_a_nested_schema_used_twice_is_one_definition() -> None:
    """The same Schema instance is rendered once and referenced from each place."""
    element = Schema(_scope())
    document = to_json_schema(Schema({"a": element, "b": [element]}))

    assert document["properties"]["a"] == _REFERENCE
    assert document["properties"]["b"] == {"type": "array", "items": _REFERENCE}
    assert list(document["$defs"]) == ["schema1"]


def test_two_equal_schemas_are_two_definitions() -> None:
    """Only the same instance is shared, two schemas that look alike are not merged."""
    document = to_json_schema(Schema({"a": Schema(_scope()), "b": Schema(_scope())}))

    assert list(document["$defs"]) == ["schema1", "schema2"]


def test_the_same_msg_used_twice_gets_a_definition_each() -> None:
    """Only a Schema renders the same wherever it stands, other scopes are not shared."""
    wrapped = Msg(_scope(), "message")
    document = to_json_schema(Schema({"a": wrapped, "b": wrapped}))

    assert list(document["$defs"]) == ["schema1", "schema2"]


def test_a_root_self_and_a_nested_one_keep_their_own_references() -> None:
    """The root keeps ``#`` while the nested scope is a definition."""
    document = to_json_schema(_HOISTED_SCHEMAS["root_beside_nested"], strict=True)

    assert document["properties"]["n"]["anyOf"][1] == {"$ref": "#"}
    assert document["properties"]["a"] == _REFERENCE
    assert document["$defs"]["schema1"]["properties"]["n"]["anyOf"][1] == _REFERENCE


def test_a_property_decoration_stays_beside_the_reference() -> None:
    """The description lands next to the ``$ref`` and never in the shared definition."""
    element = Schema(_scope())
    document = to_json_schema(
        Schema(
            {
                Optional("a", description="first"): element,
                Optional("b", description="second"): element,
                Optional("c"): element,
            }
        )
    )

    assert document["properties"]["a"] == {**_REFERENCE, "description": "first"}
    assert document["properties"]["b"] == {**_REFERENCE, "description": "second"}
    assert document["properties"]["c"] == _REFERENCE
    assert "description" not in document["$defs"]["schema1"]


def test_a_nested_conversion_does_not_disturb_the_outer_one() -> None:
    """A serializer converting another schema leaves the outer definitions alone."""
    element = Schema(Any({str: Self}, Match(r"^str$")))
    config = Schema({"schema": {str: element}})
    other = Schema({"x": Schema({Optional("y"): [Self]}), "z": Schema(_scope())})
    seen: list[dict[str, object]] = []

    def hook(node: object) -> object:
        """Convert an unrelated schema with a nested Self in the middle of the outer one."""
        if isinstance(node, Match):
            seen.append(to_json_schema(other))
            return UNSUPPORTED
        return UNSUPPORTED

    assert to_json_schema(config, custom_serializer=hook) == to_json_schema(config)
    assert seen == [to_json_schema(other)]
    assert list(seen[0]["$defs"]) == ["schema1", "schema2"]  # type: ignore[call-overload]


def test_the_definition_names_are_stable() -> None:
    """Names follow the order the recursive scopes are met, so two calls give the same document."""
    schema = Schema({"a": Schema(_scope()), "b": Schema({Optional("m"): [Self]})})

    first = to_json_schema(schema)

    assert first == to_json_schema(schema)
    assert list(first["$defs"]) == ["schema1", "schema2"]
    assert json.dumps(first) == json.dumps(to_json_schema(schema))


def _claims_defs(defs: object) -> object:
    """Build a custom serializer that gives the document a ``$defs`` of its own."""

    def hook(node: object) -> object:
        """Return the ``$defs`` for the marker callable, defer for the rest."""
        if node is _definitions_marker:
            return {"$defs": defs}
        return UNSUPPORTED

    return hook


def _definitions_marker(value: object) -> object:
    """Stand for a part of a schema a custom serializer renders."""
    return value


def test_the_definitions_are_merged_into_a_defs_the_document_already_has() -> None:
    """A ``$defs`` from a serializer keeps its entries beside the generated ones."""
    schema = Schema(All(_definitions_marker, {"a": Schema(_scope())}))

    document = to_json_schema(schema, custom_serializer=_claims_defs({"mine": {}}))

    assert list(document["$defs"]) == ["mine", "schema1"]


def test_a_generated_name_the_document_already_uses_is_refused() -> None:
    """A clash with the document's own ``$defs`` is an error, not a second render."""
    schema = Schema(All(_definitions_marker, {"a": Schema(_scope())}))

    with pytest.raises(SchemaError, match="schema1"):
        to_json_schema(
            schema, custom_serializer=_claims_defs({"schema1": {"type": "string"}})
        )


def test_definitions_cannot_join_a_defs_that_is_not_an_object() -> None:
    """There is nowhere to put them, so the conversion says so rather than dangle."""
    schema = Schema(All(_definitions_marker, {"a": Schema(_scope())}))

    with pytest.raises(SchemaError, match="not an object"):
        to_json_schema(schema, custom_serializer=_claims_defs([]))


@pytest.mark.parametrize(
    "schema",
    [
        Schema({"a": [Schema({Optional("n"): [Self]})]}),
        Schema({Optional("k"): Any(Schema({Optional("n"): [Self]}), int)}),
        Schema({"a": Schema({"b": Schema({Optional("c"): [Self]})})}),
        Schema({"k": Schema({Optional("n"): Any(Self, int)})}),
        Schema({Optional("k"): Msg({Optional("n"): [Self]}, "message")}),
        Schema({Optional("k"): Maybe({Optional("n"): [Self]})}),
        Schema(Maybe({Optional("n"): [Self]})),
        Schema(ExactSequence([{Optional("n"): [Self]}])),
        Schema({"k": SomeOf([Schema({Optional("n"): [Self]}), str], 1, 1)}),
    ],
    ids=[
        "sequence",
        "any",
        "two_levels",
        "any_inside_nested",
        "nested_msg",
        "nested_maybe",
        "root_maybe",
        "exact_sequence_position",
        "some_of",
    ],
)
def test_a_self_that_is_not_the_root_is_hoisted_wherever_it_sits(
    schema: Schema,
) -> None:
    """Every route to a nested scope renders its Self as a definition, strict included."""
    document = to_json_schema(schema, strict=True)

    assert '"$ref": "#/$defs/' in json.dumps(document)
    jsonschema.Draft202012Validator.check_schema(document)


def test_a_nested_self_keeps_an_exactly_one_some_of_as_one_of() -> None:
    """The definition is exact, so no branch is wider than its validator and ``oneOf`` holds."""
    schema = Schema({"k": SomeOf([Schema({Optional("n"): [Self]}), {"z": str}], 1, 1)})
    document = to_json_schema(schema)

    assert "oneOf" in document["properties"]["k"]
    for value in (
        {"k": {"n": [{"n": []}]}},
        {"k": {"z": "s"}},
        {"k": {"n": [], "z": "s"}},
        {"k": {}},
        {"k": {"n": [{"z": "s"}]}},
    ):
        assert _document_validates(document, value) is _accepts(schema, value)


@pytest.mark.parametrize(
    "schema",
    [
        Schema({"value": int, Optional("children"): [Self]}),
        Schema(Schema({"value": int, Optional("children"): [Self]})),
        Schema(Msg({"value": int, Optional("children"): [Self]}, "message")),
        Schema(All({"value": int, Optional("children"): [Self]}, dict)),
        Schema(Any({"value": int, Optional("children"): [Self]}, str)),
        Schema({"tree": {"value": int, Optional("children"): [Self]}}),
        {"value": int, Optional("children"): [Self]},
    ],
    ids=["schema", "wrapped", "msg", "all", "any", "plain_nested_dict", "raw_dict"],
)
def test_a_self_that_is_the_root_keeps_its_reference(schema: object) -> None:
    """These all refer to the document root, so ``$ref: "#"`` stays, strict included."""
    document = to_json_schema(schema, strict=True)

    assert '"$ref": "#"' in json.dumps(document)


def test_a_root_self_document_follows_the_schema() -> None:
    """The reference to the root accepts what the recursive schema accepts."""
    schema = Schema({"value": int, Optional("children"): [Self]})
    document = to_json_schema(schema)
    valid = {"value": 1, "children": [{"value": 2, "children": []}]}
    invalid = {"value": 1, "children": [{"value": "x"}]}

    assert _document_validates(document, valid) is _accepts(schema, valid)
    assert _document_validates(document, invalid) is _accepts(schema, invalid)


def test_an_empty_exact_sequence_is_a_valid_document() -> None:
    """``prefixItems`` must hold a schema, so the empty sequence leaves it out."""
    document = to_json_schema(Schema(ExactSequence([])), strict=True)

    jsonschema.Draft202012Validator.check_schema(document)
    assert document == {"type": "array", "items": False, "minItems": 0, "maxItems": 0}


@pytest.mark.parametrize("value", [[], [1], [[]], {}, None, "a"])
def test_an_empty_exact_sequence_accepts_only_the_empty_array(value: object) -> None:
    """The document accepts the empty array and nothing else, as the schema does."""
    schema = Schema(ExactSequence([]))

    assert _document_validates(to_json_schema(schema), value) is _accepts(schema, value)


def test_an_empty_exact_sequence_is_a_valid_document_in_every_position() -> None:
    """A mapping value, ``Maybe``, ``All`` and an exactly-one ``SomeOf`` stay valid."""
    for schema in (
        Schema({"a": ExactSequence([])}),
        Schema(Maybe(ExactSequence([]))),
        Schema(All(ExactSequence([]), list)),
        Schema(SomeOf([ExactSequence([]), [int]], 1, 1)),
    ):
        jsonschema.Draft202012Validator.check_schema(to_json_schema(schema))


def test_an_empty_sequence_schema_has_no_prefix_items() -> None:
    """An empty list or tuple schema renders the same valid empty array."""
    for node in ([], ()):
        document = to_json_schema(Schema(node))

        jsonschema.Draft202012Validator.check_schema(document)
        assert "prefixItems" not in document


def test_an_empty_exact_sequence_decodes_to_the_empty_list() -> None:
    """Reading the rendering back accepts the empty array and nothing else."""
    decoded = from_json_schema(to_json_schema(Schema(ExactSequence([]))))

    assert decoded([]) == []
    with pytest.raises(Invalid):
        decoded([1])


def test_a_non_empty_exact_sequence_keeps_its_positions() -> None:
    """Only the empty sequence changes; each position still renders."""
    document = to_json_schema(Schema(ExactSequence([int])))

    assert document == {
        "type": "array",
        "prefixItems": [{"type": "integer"}],
        "items": False,
        "minItems": 1,
        "maxItems": 1,
    }


class _Name(enum.StrEnum):
    """A string enum whose member spells a canonical alias name."""

    NEW = "new"


def test_alias_that_lists_its_canonical_as_a_str_enum_keeps_it_typed() -> None:
    """A ``StrEnum`` alias equal to the canonical name accepts it, so it stays typed."""
    schema = Schema({Alias("new", _Name.NEW, "old", accept_canonical=False): int})

    document = to_json_schema(schema)

    assert document["properties"]["new"] == {"type": "integer"}
    assert to_openapi(schema)["properties"]["new"] == {"type": "integer"}


@pytest.mark.parametrize(
    "keys",
    [
        pytest.param(("alias", "any"), id="alias_first"),
        pytest.param(("any", "alias"), id="any_first"),
    ],
)
def test_claimed_canonical_name_stays_open_beside_an_any_key(
    keys: tuple[str, str],
) -> None:
    """An ``Any`` key listing the claimed name cannot type it, in either key order."""
    parts = {
        "alias": (Alias("new", "old", accept_canonical=False), int),
        "any": (Any("new", "other"), str),
    }
    schema = Schema(dict(parts[key] for key in keys))

    # The alias drops ``new`` before the ``Any`` key could match it.
    assert schema({"new": 1}) == {}
    for document in (to_json_schema(schema), to_openapi(schema)):
        assert document["properties"]["new"] == {}
        assert document["properties"]["other"] == {"type": "string"}


def test_a_schema_that_wraps_itself_is_reported_not_looped_on() -> None:
    """A ``Schema`` holding itself ends in a ``SchemaError`` in both encoders."""
    schema = Schema({})
    schema.schema = schema

    with pytest.raises(SchemaError, match="references itself"):
        to_json_schema(schema)
    with pytest.raises(SchemaError, match="references itself"):
        to_openapi(schema)


def test_an_alias_that_accepts_its_canonical_claims_nothing_beside_an_any_key() -> None:
    """A default ``Alias`` leaves an ``Any`` key free to type every name it lists."""
    schema = Schema({Alias("new", "old"): int, Any("first", "second"): str})

    for document in (to_json_schema(schema), to_openapi(schema)):
        assert document["properties"] == {
            "new": {"type": "integer"},
            "old": {"type": "integer"},
            "first": {"type": "string"},
            "second": {"type": "string"},
        }


def test_an_empty_exact_sequence_stays_closed_beside_a_length() -> None:
    """A ``Length`` merged in by ``All`` cannot reopen the empty sequence."""
    schema = Schema(All(ExactSequence([]), Length(max=2)))

    for document in (
        to_json_schema(schema),
        to_openapi(schema, openapi_version="3.1.0"),
    ):
        assert document["items"] is False
        jsonschema.validate([], document)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate([1], document)


def test_a_schema_subclass_at_the_root_keeps_its_self_reference() -> None:
    """A ``Schema`` subclass on top is the document root, so ``Self`` points at it."""

    class TreeSchema(Schema):
        """A schema subclass that changes nothing."""

    schema = TreeSchema({Optional("children"): [Self]})

    for document in (
        to_json_schema(schema, strict=True),
        to_openapi(schema, strict=True),
    ):
        assert document["properties"]["children"]["items"] == {"$ref": "#"}


def test_a_reused_definition_still_reports_that_it_widened() -> None:
    """An exactly-one ``SomeOf`` around a reused, widened definition uses ``anyOf``."""
    element = Schema(Any(In(["A"], fold_case=True), {str: Self}))
    schema = Schema(
        {
            Optional("first"): element,
            Optional("second"): SomeOf([element, In(["b"])], 1, 1),
        }
    )
    document = to_json_schema(schema)

    assert "oneOf" not in document["properties"]["second"]
    # Only the second branch of the ``SomeOf`` takes "b", though both rendered
    # branches match it.
    assert schema({"second": "b"}) == {"second": "b"}
    jsonschema.validate({"second": "b"}, document)


@pytest.mark.parametrize(
    ("inner", "keyword", "empty"),
    [
        pytest.param({Optional("n"): [Self]}, "minProperties", {}, id="object"),
        pytest.param([Any(int, Self)], "minItems", [], id="array"),
    ],
)
def test_a_length_beside_a_reference_lands_on_the_keyword_of_its_type(
    inner: object, keyword: str, empty: object
) -> None:
    """The type behind a reference decides which length keyword a ``Length`` gets."""
    schema = Schema({"a": All(Schema(inner), Length(min=1))})
    document = to_json_schema(schema, strict=True)

    assert document["properties"]["a"][keyword] == 1
    assert "minLength" not in document["properties"]["a"]
    # The bound stays beside the reference and out of the shared definition.
    assert keyword not in next(iter(document["$defs"].values()))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"a": empty}, document)


def test_a_length_beside_a_reference_to_the_root_keeps_its_typed_branches() -> None:
    """The root is not a finished definition, so its type cannot be asked.

    The bounds keep one typed branch per sized type, and the reference intersects
    them, so the empty object the root would be is still turned away.
    """
    schema = Schema({Optional("n"): All(Self, Length(min=1))})
    document = to_json_schema(schema)

    assert document["properties"]["n"] == {
        "allOf": [
            {"$ref": "#"},
            {
                "anyOf": [
                    {"type": "string", "minLength": 1},
                    {"type": "array", "minItems": 1},
                    {"type": "object", "minProperties": 1},
                ]
            },
        ]
    }
    with pytest.raises(Invalid):
        schema({"n": {}})
    assert not jsonschema.Draft202012Validator(document).is_valid({"n": {}})


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        pytest.param(
            Schema(
                {
                    "k": Schema(
                        Any(
                            [SomeOf([Self, In(["b"])], 1, 1)],
                            Match(re.compile("a", re.IGNORECASE)),
                        )
                    )
                }
            ),
            {"k": ["b"]},
            id="widening_in_a_later_branch",
        ),
        pytest.param(
            Schema(
                {
                    "a": Schema(
                        {
                            Optional("n"): SomeOf([Self, {"x": str}], 1, 1),
                            Optional("x"): Match(re.compile("^ok$", re.IGNORECASE)),
                        }
                    )
                }
            ),
            {"a": {"n": {"x": "zzz"}}},
            id="widening_in_a_later_key",
        ),
        pytest.param(
            Schema(
                {
                    Optional("n"): SomeOf([Self, {"x": str}], 1, 1),
                    Optional("x"): Match(re.compile("^ok$", re.IGNORECASE)),
                }
            ),
            {"n": {"x": "zzz"}},
            id="at_the_root",
        ),
    ],
)
def test_exactly_one_beside_a_self_does_not_wait_for_a_later_widening(
    schema: Schema, value: object
) -> None:
    """A ``Self`` branch may still widen, so the ``SomeOf`` does not claim ``oneOf``."""
    document = to_json_schema(schema)

    assert "oneOf" not in json.dumps(document)
    assert schema(value) == value
    jsonschema.validate(value, document)


def test_exactly_one_beside_a_finished_recursive_scope_keeps_one_of() -> None:
    """A scope that is complete and exact is a branch ``oneOf`` can rely on."""
    schema = Schema({"k": SomeOf([Schema({Optional("n"): [Self]}), str], 1, 1)})

    assert "oneOf" in to_json_schema(schema)["properties"]["k"]


def test_a_finished_scope_that_widened_is_seen_by_an_exactly_one_around_it() -> None:
    """A recursive scope that did widen makes the ``SomeOf`` around it use ``anyOf``."""
    widened = Schema(
        {Optional("n"): [Self], Optional("x"): Match(re.compile("^ok$", re.IGNORECASE))}
    )
    schema = Schema({"k": SomeOf([widened, {"x": int}], 1, 1)})
    document = to_json_schema(schema)

    assert "oneOf" not in document["properties"]["k"]


def test_an_any_of_fallback_inside_a_scope_is_a_widening_of_that_scope() -> None:
    """An exactly-one around a scope that fell back to ``anyOf`` falls back too."""
    recursive = Schema(
        {Optional("n"): SomeOf([Self, {"x": str}], 1, 1), Optional("x"): str}
    )
    schema = Schema({"k": SomeOf([recursive, {"n": {"x": str}}], 1, 1)})
    document = to_json_schema(schema)

    # The recursive scope takes this value in its rendering but not as a
    # validator, so only the second branch of the outer ``SomeOf`` accepts it.
    value = {"k": {"n": {"x": "hi"}}}
    assert schema(value) == value
    assert "oneOf" not in document["properties"]["k"]
    jsonschema.validate(value, document)


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            Schema({"a": Schema({Optional("n"): SomeOf([Self, int], 1, 1)})}),
            id="nested",
        ),
        pytest.param(Schema({Optional("n"): SomeOf([Self, int], 1, 1)}), id="root"),
    ],
)
def test_strict_refuses_an_exactly_one_that_fell_back_beside_a_self(
    schema: Schema,
) -> None:
    """The ``anyOf`` fallback is a loss, so strict mode says so."""
    assert "oneOf" not in json.dumps(to_json_schema(schema))
    with pytest.raises(SchemaError, match="exactly-one SomeOf"):
        to_json_schema(schema, strict=True)


def test_strict_accepts_an_exactly_one_around_a_finished_exact_scope() -> None:
    """Nothing is lost when the recursive scope is a complete, exact branch."""
    schema = Schema({"k": SomeOf([Schema({Optional("n"): [Self]}), str], 1, 1)})

    assert "oneOf" in to_json_schema(schema, strict=True)["properties"]["k"]


def test_an_export_made_inside_a_custom_serializer_reports_nothing_outward() -> None:
    """What a nested export widened is about its own document, not the outer one."""

    def custom(node: object) -> object:
        """Export an unrelated recursive schema on the side, then defer."""
        if node is int:
            to_json_schema(Schema({Optional("children"): [Self]}))
        return UNSUPPORTED

    schema = Schema(SomeOf([int, str], 1, 1))
    document = to_json_schema(schema, strict=True, custom_serializer=custom)

    assert document == {"oneOf": [{"type": "integer"}, {"type": "string"}]}


# A decoded ``$ref`` goes back out as a reference to a definition under ``$defs``.
_TREE = {
    "$defs": {
        "node": {
            "type": "object",
            "properties": {
                "v": {"type": "integer"},
                "kids": {"type": "array", "items": {"$ref": "#/$defs/node"}},
            },
            "required": ["v"],
        }
    },
    "$ref": "#/$defs/node",
}
_SHARED = {
    "type": "object",
    "properties": {"a": {"$ref": "#/$defs/p"}, "b": {"$ref": "#/$defs/p"}},
    "$defs": {"p": {"type": "string", "minLength": 2}},
}
_CHAIN = {
    "$defs": {
        "c0": {"$ref": "#/$defs/c1"},
        "c1": {"$ref": "#/$defs/c2"},
        "c2": {"type": "string"},
    },
    "type": "object",
    "properties": {"a": {"$ref": "#/$defs/c0"}, "b": {"$ref": "#/$defs/c0"}},
}
_ROOT = {
    "type": "object",
    "properties": {"n": {"$ref": "#"}, "v": {"type": "integer"}},
}
_ESCAPED = {
    "$defs": {"a/b": {"type": "string"}, "c~d": {"type": "integer"}},
    "type": "object",
    "properties": {"p": {"$ref": "#/$defs/a~1b"}, "q": {"$ref": "#/$defs/c~0d"}},
}
_BOTH_MODES = {
    "$defs": {"p": {"type": "object", "properties": {"v": {"type": "integer"}}}},
    "type": "object",
    "properties": {
        "a": {"$ref": "#/$defs/p"},
        "b": {"anyOf": [{"$ref": "#/$defs/p"}, {"type": "null"}]},
    },
}
_BESIDE_KEYWORDS = {
    "$defs": {"s": {"type": "string"}, "arr": {"type": "array"}},
    "type": "object",
    "properties": {
        "a": {"$ref": "#/$defs/s", "minLength": 2},
        "b": {"$ref": "#/$defs/arr", "minLength": 2},
    },
}
_EXACTLY_ONE_AROUND = {
    "$defs": {
        "e": {
            "anyOf": [
                {"type": "integer"},
                {"type": "object", "properties": {"l": {"$ref": "#/$defs/e"}}},
            ]
        }
    },
    "oneOf": [{"$ref": "#/$defs/e"}, {"type": "string"}],
}
_EXACTLY_ONE_INSIDE = {
    "$defs": {
        "t": {
            "type": "object",
            "properties": {
                "n": {"oneOf": [{"$ref": "#/$defs/t"}, {"type": "integer"}]}
            },
        }
    },
    "$ref": "#/$defs/t",
}

_DECODED_REFERENCES = {
    "tree": _TREE,
    "shared": _SHARED,
    "chain": _CHAIN,
    "root": _ROOT,
    "escaped": _ESCAPED,
    "both_modes": _BOTH_MODES,
    "beside_keywords": _BESIDE_KEYWORDS,
    "exactly_one_around": _EXACTLY_ONE_AROUND,
    "exactly_one_inside": _EXACTLY_ONE_INSIDE,
}

_REFERENCE_VALUES = [
    None,
    1,
    2.5,
    "a",
    "ab",
    [],
    [1],
    ["ab"],
    {},
    {"v": 1},
    {"v": "x"},
    {"v": 1, "kids": [{"v": 2, "kids": []}]},
    {"v": 1, "kids": [{"v": "x"}]},
    {"v": 1, "kids": [{}]},
    {"a": "ab", "b": "abc"},
    {"a": "a"},
    {"a": "ab", "b": "a"},
    {"a": 1},
    {"a": {"v": 1}, "b": {"v": 1, "w": 2}},
    {"a": {"v": 1, "w": 2}},
    {"b": None},
    {"b": [1]},
    {"b": ["a", "b", "c"]},
    {"n": {"v": 1}, "v": 1},
    {"n": {"n": {"v": "x"}}},
    {"p": "s", "q": 1},
    {"p": 1},
    {"l": {"l": 1}},
    {"l": {"l": "x"}},
    {"n": 1},
    {"n": {"n": 1}},
    {"n": {"n": "x"}},
]


def _round_trip(document: dict[str, object]) -> dict[str, object]:
    """Decode a JSON Schema document and render it again."""
    return to_json_schema(from_json_schema(document))


def test_a_decoded_recursive_reference_keeps_its_definition() -> None:
    """A tree reads back as the reference to its definition, under the same name."""
    assert _round_trip(_TREE) == {
        "$ref": "#/$defs/node",
        "$defs": {
            "node": {
                "type": "object",
                "properties": {
                    "v": {"type": "integer"},
                    "kids": {"type": "array", "items": {"$ref": "#/$defs/node"}},
                },
                "additionalProperties": False,
                "required": ["v"],
            }
        },
    }


def test_a_shared_reference_is_one_definition() -> None:
    """Two uses of the same definition render it once and refer to it twice."""
    document = _round_trip(_SHARED)

    assert document["properties"] == {
        "a": {"$ref": "#/$defs/p"},
        "b": {"$ref": "#/$defs/p"},
    }
    assert document["$defs"] == {"p": {"type": "string", "minLength": 2}}


def test_a_chain_of_references_keeps_every_link() -> None:
    """Each link is its own definition, rendered once, never inlined into the next."""
    document = _round_trip(_CHAIN)

    assert document["$defs"] == {
        "c0": {"$ref": "#/$defs/c1"},
        "c1": {"$ref": "#/$defs/c2"},
        "c2": {"type": "string"},
    }


def test_a_reference_to_the_document_root_gets_a_generated_name() -> None:
    """A ``$ref: "#"`` is a definition of its own, never written back as ``#``."""
    document = _round_trip(_ROOT)

    assert document["properties"]["n"] == {"$ref": "#/$defs/schema1"}
    assert document["$defs"]["schema1"]["properties"]["n"] == {
        "$ref": "#/$defs/schema1"
    }


@pytest.mark.parametrize(
    "pointer",
    ["#/properties/y", "#/$defs/p/properties/v"],
    ids=["outside_defs", "inside_a_definition"],
)
def test_a_pointer_that_names_no_definition_gets_a_generated_name(
    pointer: str,
) -> None:
    """Only a pointer to one whole definition has a name worth keeping."""
    document = _round_trip(
        {
            "$defs": {"p": {"properties": {"v": {"type": "string"}}}},
            "type": "object",
            "properties": {"x": {"$ref": pointer}, "y": {"type": "string"}},
        }
    )

    assert document["properties"]["x"] == {"$ref": "#/$defs/schema1"}
    assert document["$defs"] == {"schema1": {"type": "string"}}


@pytest.mark.parametrize(
    "prefix",
    ["#/definitions/", "#/components/schemas/"],
    ids=["definitions", "openapi"],
)
def test_a_definition_keeps_its_name_from_any_definitions_section(prefix: str) -> None:
    """``definitions`` and an OpenAPI ``components/schemas`` keep their names too."""
    section = {"Pet": {"type": "string"}}
    nested = (
        {"definitions": section}
        if prefix == "#/definitions/"
        else {"components": {"schemas": section}}
    )
    document = _round_trip(
        {**nested, "type": "array", "items": {"$ref": f"{prefix}Pet"}}
    )

    assert document["items"] == {"$ref": "#/$defs/Pet"}
    assert document["$defs"] == {"Pet": {"type": "string"}}


def test_a_name_with_a_slash_or_tilde_is_escaped_in_the_reference() -> None:
    """The definition keeps its name, and the reference escapes it as a JSON pointer."""
    document = _round_trip(_ESCAPED)

    assert document["properties"] == {
        "p": {"$ref": "#/$defs/a~1b"},
        "q": {"$ref": "#/$defs/c~0d"},
    }
    assert set(document["$defs"]) == {"a/b", "c~d"}
    assert _document_validates(document, {"p": "s", "q": 1})
    assert not _document_validates(document, {"p": 1})


@pytest.mark.parametrize("name", ["has space", "50%", "naïve", 'q"uote', "a#b"])
def test_a_name_a_reference_would_have_to_percent_encode_is_not_kept(
    name: str,
) -> None:
    """The decoder reads a pointer as written, so such a name gets a generated one."""
    escaped = name.replace("~", "~0").replace("/", "~1")
    document = _round_trip(
        {
            "$defs": {name: {"type": "string"}},
            "type": "object",
            "properties": {"p": {"$ref": f"#/$defs/{escaped}"}},
        }
    )

    assert document["properties"]["p"] == {"$ref": "#/$defs/schema1"}
    assert document["$defs"] == {"schema1": {"type": "string"}}


def test_a_pointer_decoded_inside_and_outside_a_combinator_is_two_definitions() -> None:
    """The decoder builds the target twice, open and closed, so each keeps its own."""
    document = _round_trip(_BOTH_MODES)

    assert document["properties"]["a"] == {"$ref": "#/$defs/p"}
    assert document["properties"]["b"]["anyOf"][0] == {"$ref": "#/$defs/p_2"}
    assert document["$defs"]["p"]["additionalProperties"] is False
    assert document["$defs"]["p_2"]["additionalProperties"] is True


_DEFINED_AS_SCHEMA1 = {
    "$defs": {"schema1": {"type": "string"}},
    "type": "object",
    "properties": {"p": {"$ref": "#/$defs/schema1"}},
}


@pytest.mark.parametrize(
    ("first", "decoded_name", "self_name"),
    [("d", "schema1", "schema2"), ("s", "schema1_2", "schema1")],
    ids=["decoded_first", "self_first"],
)
def test_a_decoded_name_and_a_nested_self_never_share_a_definition(
    first: str, decoded_name: str, self_name: str
) -> None:
    """A decoded ``schema1`` and a nested ``Self`` get a name each, whichever comes first."""
    parts = {
        "d": from_json_schema(_DEFINED_AS_SCHEMA1),
        "s": Schema({Optional("n"): [Self]}),
    }
    order = sorted(parts, key=lambda key: key != first)
    schema = Schema({key: parts[key] for key in order})

    document = to_json_schema(schema, strict=True)

    assert document["properties"]["d"]["properties"]["p"] == {
        "$ref": f"#/$defs/{decoded_name}"
    }
    assert document["properties"]["s"] == {"$ref": f"#/$defs/{self_name}"}
    assert document["$defs"][decoded_name] == {"type": "string"}
    assert document["$defs"][self_name]["properties"]["n"]["items"] == {
        "$ref": f"#/$defs/{self_name}"
    }


def test_a_decoded_schema_inside_a_self_scope_leaves_the_binding_alone() -> None:
    """A ``Self`` around a decoded reference still refers to its own scope."""
    decoded = from_json_schema(_SHARED)
    schema = Schema({"k": Schema({Optional("n"): [Self], Optional("d"): decoded})})

    document = to_json_schema(schema, strict=True)

    assert document["properties"]["k"] == {"$ref": "#/$defs/schema1"}
    scope = document["$defs"]["schema1"]["properties"]
    assert scope["n"]["items"] == {"$ref": "#/$defs/schema1"}
    assert scope["d"]["properties"]["a"] == {"$ref": "#/$defs/p"}


def test_an_exactly_one_inside_a_recursive_definition_falls_back_as_beside_a_self() -> (
    None
):
    """A branch that refers back to the definition still open makes ``oneOf`` an ``anyOf``."""
    document = _round_trip(_EXACTLY_ONE_INSIDE)

    assert "oneOf" not in json.dumps(document)
    with pytest.raises(SchemaError, match="exactly-one SomeOf"):
        to_json_schema(from_json_schema(_EXACTLY_ONE_INSIDE), strict=True)


def test_an_exactly_one_around_a_finished_recursive_definition_keeps_one_of() -> None:
    """The definition is complete and exact by then, so ``oneOf`` can rely on it."""
    document = to_json_schema(from_json_schema(_EXACTLY_ONE_AROUND), strict=True)

    assert document["oneOf"] == [{"$ref": "#/$defs/e"}, {"type": "string"}]


def test_a_definition_settles_what_another_one_refers_back_to_it() -> None:
    """The references from inside a nested definition count until the outer one is done.

    ``b`` is rendered inside ``a`` and refers back to it, so the ``oneOf`` around
    ``b``'s first use still keeps its form once ``b`` is done. ``a``, used again
    later in an exactly-one, was only ever as exact as the open ``b`` around it,
    which is counted as widened: the safe side.
    """
    document = _round_trip(
        {
            "$defs": {
                "a": {"type": "object", "properties": {"b": {"$ref": "#/$defs/b"}}},
                "b": {"type": "object", "properties": {"a": {"$ref": "#/$defs/a"}}},
            },
            "type": "object",
            "properties": {
                "x": {"oneOf": [{"$ref": "#/$defs/b"}, {"type": "integer"}]},
                "y": {"oneOf": [{"$ref": "#/$defs/a"}, {"type": "integer"}]},
            },
        }
    )

    assert "oneOf" in document["properties"]["x"]
    assert "anyOf" in document["properties"]["y"]


def test_keywords_beside_a_reference_stay_where_they_were() -> None:
    """A ``minLength`` beside a reference to an array is not read as ``minItems``."""
    document = _round_trip(_BESIDE_KEYWORDS)

    assert document["properties"] == {
        "a": {"$ref": "#/$defs/s", "minLength": 2},
        "b": {"$ref": "#/$defs/arr", "minLength": 2},
    }
    assert _document_validates(document, {"b": [1]})
    assert not _document_validates(document, {"a": "x"})


@pytest.mark.parametrize(
    "document", _DECODED_REFERENCES.values(), ids=_DECODED_REFERENCES
)
def test_a_decoded_reference_document_is_never_narrower(
    document: dict[str, object],
) -> None:
    """Every value the decoded schema takes is valid against its rendering."""
    schema = from_json_schema(document)
    rendered = to_json_schema(schema)

    jsonschema.Draft202012Validator.check_schema(rendered)
    for value in _REFERENCE_VALUES:
        if _accepts(schema, value):
            assert _document_validates(rendered, value), value


@pytest.mark.parametrize(
    "document", _DECODED_REFERENCES.values(), ids=_DECODED_REFERENCES
)
def test_a_decoded_reference_document_settles_after_one_trip(
    document: dict[str, object],
) -> None:
    """A second trip gives the first one back, definition names included."""
    once = _round_trip(document)

    assert _round_trip(once) == once


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_to_openapi_still_renders_a_decoded_reference_open(version: str) -> None:
    """OpenAPI has no place for the definitions yet, so the reference stays open."""
    schema = from_json_schema(_SHARED)

    document = to_openapi(schema, openapi_version=version)

    assert document["properties"] == {"a": {}, "b": {}}
    with pytest.raises(SchemaError, match="would widen to an open schema"):
        to_openapi(schema, openapi_version=version, strict=True)


def test_a_decoded_name_the_document_already_uses_is_refused() -> None:
    """A clash with a ``$defs`` a serializer returned is an error, as for a ``Self``."""
    schema = Schema(All(_definitions_marker, from_json_schema(_SHARED)))

    with pytest.raises(SchemaError, match="decoded \\$ref p, which"):
        to_json_schema(schema, custom_serializer=_claims_defs({"p": {}}))


# The wrappers the engine hands an enclosing extra-key policy on through, each
# holding a mapping that policy reaches. The exactly-one ``SomeOf`` pairs the
# mapping with a scalar branch, so its ``oneOf`` has only one branch to match,
# and puts the mapping last: under ``REMOVE_EXTRA`` a branch after it would see
# the value with its keys dropped, which no count over the input describes.
_POLICY_INHERITING = {
    "dict value": {"x": int},
    "list": [{"x": int}],
    "Any": Any({"x": int}, str),
    "All": All({"x": int}),
    "Union": Union({"x": int}, str),
    "Switch": Switch({"x": int}),
    "SomeOf at least one": SomeOf([{"x": int}, str], min_valid=1),
    "SomeOf exactly one": SomeOf([str, {"x": int}], min_valid=1, max_valid=1),
    "Maybe": Maybe({"x": int}),
    "Maybe in Any": Any(Maybe({"x": int}), str),
    "Any in Maybe": Maybe(Any({"x": int}, str)),
    "Any in All": All(Any({"x": int})),
    "list in Maybe": Maybe([{"x": int}]),
    "Maybe in a list": [Maybe({"x": int})],
    "two levels deep": {"a": {"b": Maybe({"x": int})}},
    "Remove key in Maybe": Maybe({"x": int, Remove("r"): int}),
    "str key in Maybe": Maybe({"x": int, str: int}),
    "Extra key in Maybe": Maybe({"x": int, Extra: int}),
}

# The wrappers that compile their contents under their own policy, so a mapping
# inside one stays closed whatever the enclosing schema says.
_POLICY_BOUNDARIES = {
    "Schema in Maybe": Maybe(Schema({"x": int})),
    "Schema in Any": Any(Schema({"x": int}), str),
    "Msg": Msg({"x": int}, "bad"),
    "Msg in Maybe": Maybe(Msg({"x": int}, "bad")),
    "ExactSequence": ExactSequence([{"x": int}]),
}

_POLICY_OBJECTS = [
    {"x": 1},
    {"x": 1, "y": 2},
    {"x": "s"},
    {"x": "s", "y": 2},
    {"x": 1, "r": 3},
    {"x": 1, "r": "s"},
    {"y": 2},
    {},
]

# Each object as the value itself, as a list item, and two levels down, so every
# wrapper sees it in the shape it takes and in the shapes it rejects.
_POLICY_VALUES = [
    *_POLICY_OBJECTS,
    *([item] for item in _POLICY_OBJECTS),
    *({"a": {"b": item}} for item in _POLICY_OBJECTS),
    None,
    "s",
    [None],
]


@pytest.mark.parametrize("extra", [PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize(
    "wrapped",
    [*_POLICY_INHERITING.values(), *_POLICY_BOUNDARIES.values()],
    ids=[*_POLICY_INHERITING, *_POLICY_BOUNDARIES],
)
def test_a_nested_mapping_follows_the_extra_policy_the_engine_hands_it(
    wrapped: object, extra: int
) -> None:
    """The document accepts exactly what the schema accepts, without widening."""
    schema = Schema({"k": wrapped}, extra=extra)
    document = to_json_schema(schema, strict=True)

    for value in _POLICY_VALUES:
        data = {"k": value}
        assert _document_validates(document, data) is _accepts(schema, data)


@pytest.mark.parametrize("extra", [ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize(
    "wrapped", _POLICY_INHERITING.values(), ids=list(_POLICY_INHERITING)
)
def test_an_open_policy_opens_the_mapping_inside_a_wrapper(
    wrapped: object, extra: int
) -> None:
    """An extra key the engine accepts in the nested mapping, the document accepts."""
    schema = Schema({"k": wrapped}, extra=extra)
    document = to_json_schema(schema)
    extra_key = {"x": 1, "y": 2}

    data = [
        {"k": shaped}
        for shaped in (extra_key, [extra_key], {"a": {"b": extra_key}})
        if _accepts(schema, {"k": shaped})
    ]

    assert data
    assert all(_document_validates(document, value) for value in data)


@pytest.mark.parametrize("extra", [ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize(
    "wrapped", _POLICY_BOUNDARIES.values(), ids=list(_POLICY_BOUNDARIES)
)
def test_a_wrapper_with_its_own_policy_keeps_its_mapping_closed(
    wrapped: object, extra: int
) -> None:
    """The mapping rejects the extra key the open schema around the wrapper allows."""
    schema = Schema({"k": wrapped}, extra=extra)
    document = to_json_schema(schema)

    for value in ({"x": 1, "y": 2}, [{"x": 1, "y": 2}]):
        assert not _accepts(schema, {"k": value})
        assert not _document_validates(document, {"k": value})


@pytest.mark.parametrize("extra", [ALLOW_EXTRA, REMOVE_EXTRA])
@pytest.mark.parametrize(
    ("sequence", "as_list"),
    [(({"x": int},), [{"x": int}]), ({Maybe({"x": int})}, [Maybe({"x": int})])],
    ids=["tuple", "set"],
)
def test_a_tuple_or_set_hands_the_policy_on_like_a_list(
    sequence: object, as_list: object, extra: int
) -> None:
    """A tuple and a set render their items the way a list does, policy included."""
    rendered = to_json_schema(Schema({"k": sequence}, extra=extra))
    expected = to_json_schema(Schema({"k": as_list}, extra=extra))

    assert rendered["properties"]["k"]["items"] == expected["properties"]["k"]["items"]


def test_a_partial_variable_key_in_an_open_maybe_is_a_widening() -> None:
    """The open policy reaches the mapping in the Maybe, and strict refuses the loss."""
    schema = Schema({"k": Maybe({"x": int, int: int})}, extra=ALLOW_EXTRA)

    with pytest.raises(SchemaError, match="on an open mapping"):
        to_json_schema(schema, strict=True)


def _drops_under_remove(mapping: object) -> Schema:
    """Wrap a mapping in a schema of its own that drops undeclared keys."""
    return Schema(mapping, extra=REMOVE_EXTRA)


# Pipelines whose later parts validate the value an earlier part returned with
# keys dropped, each with the policy it runs under and values to try. One entry
# per way a part can reach a mapping that drops keys.
_DROPPED_KEYS_PIPELINES = {
    "SomeOf exactly one": (
        SomeOf([{"x": int}, {"y": int}], min_valid=1, max_valid=1),
        REMOVE_EXTRA,
        [{"x": 1, "y": "bad"}, {"x": 1}, {"y": 1}, {"x": 1, "y": 2}, {}],
    ),
    "SomeOf every branch": (
        SomeOf([{"x": int}, {"x": int, "y": str}], min_valid=2, max_valid=2),
        REMOVE_EXTRA,
        [{"x": 1, "y": 5}, {"x": 1}, {"x": "bad", "y": "s"}],
    ),
    "All with a required key after": (
        All({"x": int}, {Required("y"): int}),
        REMOVE_EXTRA,
        [{"x": 1, "y": 2}, {"y": 2}, {"x": 1}],
    ),
    "All with a typed key after": (
        All({"x": int}, {"y": int}),
        REMOVE_EXTRA,
        [{"x": 1, "y": "bad"}, {"x": "bad"}, {"x": 1}],
    ),
    "list of mappings": (
        All([{"x": int}], [{"x": int, "y": int}]),
        REMOVE_EXTRA,
        [[{"x": 1, "y": "bad"}], [{"x": "bad"}]],
    ),
    "Remove element": (
        All([Remove({"x": int}), str], [str]),
        REMOVE_EXTRA,
        [[{"x": 1, "y": 2}, "a"], ["a"], [1]],
    ),
    "combinator": (
        All(Any({"x": int}, str), {"y": int}),
        REMOVE_EXTRA,
        [{"x": 1, "y": "bad"}, "s", {"x": "bad"}],
    ),
    "Maybe": (
        All(Maybe({"x": int}), {"y": int}),
        REMOVE_EXTRA,
        [{"x": 1, "y": "bad"}, None, {"x": "bad"}],
    ),
    "Self": (
        {Optional("a"): All([Self], Length(max=1))},
        REMOVE_EXTRA,
        [{"a": [{"b": 1}]}, {"a": [{}, {}]}, {}],
    ),
    "nested Schema": (
        All(_drops_under_remove({"x": int}), {"x": int}),
        PREVENT_EXTRA,
        [{"x": 1, "y": 2}, {"x": "bad"}, {"x": 1}],
    ),
    "nested Schema in a value": (
        All({"k": _drops_under_remove({"x": int})}, {"k": {"x": int, "y": int}}),
        PREVENT_EXTRA,
        [{"k": {"x": 1, "y": "bad"}}, {"k": {"x": "bad"}}],
    ),
    "nested Schema in a Msg": (
        All(Msg(_drops_under_remove({"x": int}), "bad"), {"x": int}),
        PREVENT_EXTRA,
        [{"x": 1, "y": 2}, {"x": "bad"}],
    ),
    "nested Schema in an ExactSequence": (
        All(ExactSequence([_drops_under_remove({"x": int})]), [{"x": int}]),
        PREVENT_EXTRA,
        [[{"x": 1, "y": 2}], [{"x": "bad"}]],
    ),
}


@pytest.mark.parametrize(
    ("wrapped", "extra", "values"),
    _DROPPED_KEYS_PIPELINES.values(),
    ids=list(_DROPPED_KEYS_PIPELINES),
)
def test_a_part_after_dropped_keys_is_never_narrower(
    wrapped: object, extra: int, values: list[object]
) -> None:
    """The document accepts every value the pipeline does, and strict refuses it."""
    schema = Schema(wrapped, extra=extra)
    document = to_json_schema(schema)

    for value in values:
        if _accepts(schema, value):
            assert _document_validates(document, value)

    with pytest.raises(SchemaError, match="drops keys"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("wrapped", "extra"),
    [
        (All(dict, {"x": int}), REMOVE_EXTRA),
        (All(int, {"x": int}), REMOVE_EXTRA),
        (SomeOf([str, {"x": int}], min_valid=1, max_valid=1), REMOVE_EXTRA),
        (SomeOf([{"x": int}, {"y": int}], min_valid=1), REMOVE_EXTRA),
        (All({"x": int}, {"y": int}), ALLOW_EXTRA),
        (SomeOf([{"x": int}, {"y": int}], min_valid=1, max_valid=1), ALLOW_EXTRA),
    ],
    ids=[
        "All with the mapping last",
        "All of a type and a mapping",
        "SomeOf with the mapping last",
        "SomeOf at least one",
        "All under ALLOW_EXTRA",
        "SomeOf under ALLOW_EXTRA",
    ],
)
def test_a_pipeline_that_sees_the_input_stays_exact(
    wrapped: object, extra: int
) -> None:
    """Without a part after dropped keys, the document is exact and strict allows it."""
    schema = Schema(wrapped, extra=extra)
    document = to_json_schema(schema, strict=True)

    for value in ({"x": 1}, {"x": 1, "y": 2}, {"x": 1, "y": "s"}, {"y": 1}, {}, 1):
        assert _document_validates(document, value) is _accepts(schema, value)


@pytest.mark.parametrize(
    "catch_all",
    [Extra, str, object, Optional(str), Optional(Extra)],
    ids=[
        "Extra",
        "str",
        "object",
        "Optional(str)",
        "Optional(Extra)",
    ],
)
def test_a_mapping_that_catches_every_key_drops_none(catch_all: object) -> None:
    """With a catch-all key REMOVE_EXTRA has nothing to drop, so a later part is exact."""
    schema = Schema(All({catch_all: int}, Length(min=1)), extra=REMOVE_EXTRA)
    document = to_json_schema(schema, strict=True)

    for value in ({"x": 1}, {"x": 1, "y": 2}, {"x": "s"}, {}, 1):
        assert _document_validates(document, value) is _accepts(schema, value)


@pytest.mark.parametrize(
    "mapping",
    [{Extra: int, Remove("r"): int}, {Extra: {"x": int}}, {Remove(Extra): int}],
    ids=["a Remove key beside it", "a mapping among its values", "a Remove catch-all"],
)
def test_a_catch_all_key_does_not_hide_other_dropped_keys(mapping: object) -> None:
    """Keys still dropped beside or below a catch-all key are reported under strict."""
    schema = Schema(All(mapping, Length(min=1)), extra=REMOVE_EXTRA)

    with pytest.raises(SchemaError, match="drops keys"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize("extra", [ALLOW_EXTRA, REMOVE_EXTRA])
def test_a_decoded_typeless_object_keeps_its_own_extra_policy(extra: int) -> None:
    """A decoded object without a type is closed by its document, whatever wraps it."""
    decoded = from_json_schema(
        {"properties": {"x": {"type": "integer"}}, "additionalProperties": False}
    )
    schema = Schema({"k": decoded.schema}, extra=extra)
    document = to_json_schema(schema, strict=True)

    for value in ({"k": {"x": 1}}, {"k": {"x": 1, "y": 2}}, {"k": 1}):
        assert _document_validates(document, value) is _accepts(schema, value)


def test_a_some_of_counting_none_after_dropped_keys_opens() -> None:
    """With no lower bound there is nothing to keep, so the count opens."""
    schema = Schema(
        SomeOf([{"x": int}, {"y": int}], min_valid=0, max_valid=1),
        extra=REMOVE_EXTRA,
    )

    assert to_json_schema(schema) == {}


def _unhinted(value: object) -> object:
    """Pass the value through; a plain function has no JSON Schema form."""
    return value


_FORBIDDEN_MAPPINGS = {
    "literal": ({Forbidden("a"): object, "b": int}, PREVENT_EXTRA),
    "literal under ALLOW_EXTRA": ({Forbidden("a"): object, "b": int}, ALLOW_EXTRA),
    "literal with a value schema": ({Forbidden("a"): int, "b": int}, PREVENT_EXTRA),
    "literal with a message": (
        {Forbidden("a", msg="not here"): object, "b": int},
        ALLOW_EXTRA,
    ),
    "literal with an unrenderable value": (
        {Forbidden("a"): _unhinted, "b": int},
        PREVENT_EXTRA,
    ),
    "type key": ({Forbidden(str): object, "b": int}, PREVENT_EXTRA),
    "type key under ALLOW_EXTRA": ({Forbidden(str): object, "b": int}, ALLOW_EXTRA),
    "type key under REMOVE_EXTRA": (
        {Forbidden(str): object, "b": int},
        REMOVE_EXTRA,
    ),
    "key matching no JSON name": ({Forbidden(int): object, "b": int}, PREVENT_EXTRA),
    "key matching no JSON name under ALLOW_EXTRA": (
        {Forbidden(int): object, "b": int},
        ALLOW_EXTRA,
    ),
    "Any of names": ({Forbidden(Any("a", "c")): object, "b": int}, PREVENT_EXTRA),
    "Any of names under ALLOW_EXTRA": (
        {Forbidden(Any("a", "c")): object, "b": int},
        ALLOW_EXTRA,
    ),
    "Any of names under REMOVE_EXTRA": (
        {Forbidden(Any("a", "c")): object, "b": int},
        REMOVE_EXTRA,
    ),
    "Any of names beside a literal": (
        {Forbidden(Any("a", "c")): object, "a": int},
        PREVENT_EXTRA,
    ),
    "Any of names after a literal": (
        {"a": int, Forbidden(Any("a", "c")): object},
        PREVENT_EXTRA,
    ),
    "beside a removed key": ({Forbidden(str): object, Remove("b"): int}, ALLOW_EXTRA),
}
_FORBIDDEN_VALUES = [
    {},
    {"a": 1},
    {"a": "x"},
    {"a": None},
    {"b": 1},
    {"b": "x"},
    {"a": 1, "b": 1},
    {"c": 1},
    {"c": "x"},
    {"b": 1, "c": 1},
    1,
]


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
@pytest.mark.parametrize(
    ("mapping", "extra"), _FORBIDDEN_MAPPINGS.values(), ids=list(_FORBIDDEN_MAPPINGS)
)
def test_a_forbidden_key_is_rejected_by_the_document(
    mapping: dict[object, object], extra: int, *, required: bool
) -> None:
    """The document rejects an input carrying a forbidden key, and only that."""
    schema = Schema(mapping, extra=extra, required=required)
    document = to_json_schema(schema, strict=True)

    for value in _FORBIDDEN_VALUES:
        assert _document_validates(document, value) is _accepts(schema, value), value


def test_a_forbidden_key_matching_no_json_name_leaves_the_object_open() -> None:
    """No JSON name is an int, so ``Forbidden(int)`` rejects nothing there."""
    schema = Schema({Forbidden(int): object}, extra=ALLOW_EXTRA)

    assert to_json_schema(schema, strict=True) == {
        "type": "object",
        "properties": {},
        "additionalProperties": True,
    }


def test_a_forbidden_any_of_names_rejects_only_those_names() -> None:
    """``Forbidden(Any("a", "b"))`` renders each listed name as ``false``."""
    schema = Schema({Forbidden(Any("a", "b")): object}, extra=ALLOW_EXTRA)

    assert to_json_schema(schema, strict=True) == {
        "type": "object",
        "properties": {"a": False, "b": False},
        "additionalProperties": True,
    }


def test_a_forbidden_name_another_key_takes_first_stays_open() -> None:
    """A ``Remove`` is tried before a forbidden ``Any``, so its names stay open."""
    schema = Schema({Forbidden(Any("a", "b")): object, Remove(str): str})
    document = to_json_schema(schema)

    assert _accepts(schema, {"a": "x"})
    assert _document_validates(document, {"a": "x"})
    with pytest.raises(SchemaError, match="tried for first"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
def test_a_decoded_forbidden_property_renders_back_the_same(*, closed: bool) -> None:
    """A ``false`` property decodes to ``Forbidden`` and re-encodes as ``false``."""
    document: dict[str, object] = {"type": "object", "properties": {"a": False}}
    if closed:
        document["additionalProperties"] = False

    rendered = to_json_schema(from_json_schema(document), strict=True)

    assert rendered["properties"] == {"a": False}
    assert to_json_schema(from_json_schema(rendered), strict=True) == rendered


class _NumericName:
    """A key class that validates itself, matching any name that reads as a number."""

    @classmethod
    def __probatio_validate__(cls, value: object) -> int:
        """Accept a name that converts to an integer."""
        return int(str(value))


class _EveryName(Any):
    """An ``Any`` of names whose own ``__call__`` matches every name."""

    def __call__(self, value: object) -> object:
        """Match whatever it is given, whatever names it lists."""
        return value


# A ``Forbidden`` key that matches by shape beside other variable keys, each with
# the policy it runs under. The engine tries ``Remove`` keys first, then markers,
# callables, types and ``Extra`` last, so these render exactly.
_FORBIDDEN_BESIDE_SHAPE_KEYS = {
    # ``Forbidden`` compares equal to its key, so ``str`` lands on the same entry.
    "beside str": ({Forbidden(str): object, str: int}, ALLOW_EXTRA),
    "before object": ({Forbidden(str): object, object: int}, PREVENT_EXTRA),
    "before object, open": ({Forbidden(str): object, object: int}, ALLOW_EXTRA),
    "object before str": ({Forbidden(object): object, str: int}, ALLOW_EXTRA),
    "before Extra": ({Forbidden(str): object, Extra: int}, REMOVE_EXTRA),
    "before int": ({Forbidden(str): object, int: int}, ALLOW_EXTRA),
    "before a partial key": (
        {Forbidden(str): object, Match("^z"): int, "a": int},
        PREVENT_EXTRA,
    ),
    "matching no name": ({Forbidden(int): object, str: int}, ALLOW_EXTRA),
    "matching no name before a partial key": (
        {Forbidden(int): object, Match("^z"): int},
        PREVENT_EXTRA,
    ),
    "after a Remove": ({Forbidden(str): object, Remove(str): int}, PREVENT_EXTRA),
    "after a Remove taking any value": (
        {Forbidden(str): object, Remove(str): object},
        PREVENT_EXTRA,
    ),
    "after two Remove keys": (
        {Remove(str): int, Remove(str): str, Forbidden(str): object},
        ALLOW_EXTRA,
    ),
    "after a Remove matching no name": (
        {Forbidden(str): object, Remove(int): int},
        ALLOW_EXTRA,
    ),
    "beside a literal": ({Forbidden(str): object, "a": int}, ALLOW_EXTRA),
    "Extra after str": ({str: int, Forbidden(Extra): object}, PREVENT_EXTRA),
    "Extra after an optional literal": (
        {Forbidden(Extra): object, Optional("a"): int},
        ALLOW_EXTRA,
    ),
    "self-validating class on a closed mapping": (
        {Forbidden(_NumericName): object},
        PREVENT_EXTRA,
    ),
    "Any subclass on a closed mapping": (
        {Forbidden(_EveryName("a", "b")): object},
        PREVENT_EXTRA,
    ),
    "partial on a closed mapping": ({Forbidden(Coerce(int)): object}, PREVENT_EXTRA),
}
_SHAPE_KEY_VALUES = [
    {},
    {"a": 1},
    {"a": "x"},
    {"z": 1},
    {"z": "x"},
    {"1": 1},
    {"a": 1, "z": 1},
]


@pytest.mark.parametrize(
    ("mapping", "extra"),
    _FORBIDDEN_BESIDE_SHAPE_KEYS.values(),
    ids=list(_FORBIDDEN_BESIDE_SHAPE_KEYS),
)
def test_a_forbidden_shape_key_follows_the_matching_order(
    mapping: dict[object, object], extra: int
) -> None:
    """The document rejects what the forbidden key gets first, and only that."""
    schema = Schema(mapping, extra=extra)
    document = to_json_schema(schema, strict=True)

    for value in _SHAPE_KEY_VALUES:
        assert _document_validates(document, value) is _accepts(schema, value), value


# What a ``Forbidden`` key that matches by shape rejects here depends on which
# names another key gets first, which no keyword can say.
_FORBIDDEN_SHAPE_KEYS_WIDENED = {
    "self-validating class on an open mapping": (
        {Forbidden(_NumericName): object},
        ALLOW_EXTRA,
    ),
    "Any subclass on an open mapping": (
        {Forbidden(_EveryName("a", "b")): object},
        ALLOW_EXTRA,
    ),
    "partial on an open mapping": ({Forbidden(Coerce(int)): object}, ALLOW_EXTRA),
    "partial under REMOVE_EXTRA": ({Forbidden(Coerce(int)): object}, REMOVE_EXTRA),
    "after a partial key": (
        {Optional(Coerce(int)): int, Forbidden(str): object},
        PREVENT_EXTRA,
    ),
    "after a partial Remove": (
        {Remove(Coerce(int)): int, Forbidden(str): object},
        ALLOW_EXTRA,
    ),
}


@pytest.mark.parametrize(
    ("mapping", "extra"),
    _FORBIDDEN_SHAPE_KEYS_WIDENED.values(),
    ids=list(_FORBIDDEN_SHAPE_KEYS_WIDENED),
)
def test_a_forbidden_shape_key_it_cannot_place_is_refused(
    mapping: dict[object, object], extra: int
) -> None:
    """The document is never narrower, and strict refuses the widening."""
    schema = Schema(mapping, extra=extra)
    document = to_json_schema(schema)

    for value in _SHAPE_KEY_VALUES:
        if _accepts(schema, value):
            assert _document_validates(document, value), value

    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "catch_all", [str, object, Extra], ids=["str", "object", "Extra"]
)
def test_a_partial_forbidden_key_leaves_the_rest_to_a_catch_all_key(
    catch_all: object,
) -> None:
    """A name a partial ``Forbidden`` key does not match still reaches the key after it."""
    schema = Schema({Forbidden(Coerce(int)): object, catch_all: int})
    document = to_json_schema(schema)

    for value in ({"a": 1}, {"a": "s"}, {"7": 1}, {}):
        if _accepts(schema, value):
            assert _document_validates(document, value)

    with pytest.raises(SchemaError, match="Forbidden key"):
        to_json_schema(schema, strict=True)


# A name a literal key owns, or a ``Remove`` literal passes on, beside a forbidden
# ``Any`` or a ``Forbidden`` key that takes every other name.
_FORBIDDEN_BESIDE_LITERAL_OWNERS = {
    "Any of names owned by later literals": (
        {Forbidden(str): object, Forbidden(Any("a", "b")): object, "a": int, "b": int},
        PREVENT_EXTRA,
    ),
    "Any of names beside markers on literals": (
        {Forbidden(Any("a", "b")): object, Optional("a"): int, Required("b"): str},
        PREVENT_EXTRA,
    ),
    "Any of names beside a forbidden literal": (
        {Forbidden(Any("a", "b")): object, Forbidden("a"): int},
        ALLOW_EXTRA,
    ),
    "Any of names rejecting what a Remove literal passes on": (
        {Forbidden(Any("a", "b")): object, Remove("a"): int},
        ALLOW_EXTRA,
    ),
    "Any of names after a Remove literal, closed": (
        {Remove("a"): int, Forbidden(Any("a", "b")): object},
        PREVENT_EXTRA,
    ),
    "Remove literal before a discarded key": (
        {Remove("a"): str, Remove(str): int, Forbidden(str): object, int: object},
        PREVENT_EXTRA,
    ),
}
_LITERAL_OWNER_VALUES = [
    {},
    {"a": 1},
    {"a": "x"},
    {"a": None},
    {"b": 1},
    {"b": "x"},
    {"z": 1},
    {"z": "x"},
    {"a": 1, "b": 1},
]


@pytest.mark.parametrize(
    ("mapping", "extra"),
    _FORBIDDEN_BESIDE_LITERAL_OWNERS.values(),
    ids=list(_FORBIDDEN_BESIDE_LITERAL_OWNERS),
)
def test_a_forbidden_key_leaves_a_literal_name_to_its_owner(
    mapping: dict[object, object], extra: int
) -> None:
    """A literal key keeps its name, and what a ``Remove`` passes on meets the rest."""
    schema = Schema(mapping, extra=extra)
    document = to_json_schema(schema, strict=True)

    for value in _LITERAL_OWNER_VALUES:
        assert _document_validates(document, value) is _accepts(schema, value), value


def test_an_any_subclass_tried_first_keeps_a_removed_property_open() -> None:
    """An ``Any`` subclass may take a name it does not list, so the name is contested."""
    schema = Schema(
        {
            Remove("a"): int,
            Optional(_EveryName("b")): str,
            Forbidden(Any("a")): object,
        },
        extra=ALLOW_EXTRA,
    )
    document = to_json_schema(schema)

    for value in ({"a": "x"}, {"a": 1}, {"b": "x"}, {}):
        if _accepts(schema, value):
            assert _document_validates(document, value)

    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
def test_an_any_subclass_with_its_own_call_is_not_a_set_of_names(
    *, strict: bool
) -> None:
    """What its ``__call__`` matches decides, so the names it lists get no property."""
    schema = Schema(
        {Remove(str): int, Optional(_EveryName("b")): str}, extra=ALLOW_EXTRA
    )

    # Without strict the encoder has to render; with it, refusing is an answer too.
    try:
        document = to_json_schema(schema, strict=strict)
    except SchemaError:
        assert strict
        return

    for value in ({"b": 1}, {"b": "x"}, {"z": 1}, {"z": "x"}, {}):
        if _accepts(schema, value):
            assert _document_validates(document, value)


def _rendered_or_refused(schema: object, *, strict: bool) -> object:
    """Render the schema, or name the error a refusal raised."""
    try:
        return to_json_schema(schema, strict=strict)
    except SchemaError as exc:
        return type(exc)


@pytest.mark.parametrize(("base", "placement"), call_overrides.CASES)
def test_a_subclass_with_its_own_call_never_renders_narrower(
    base: str, placement: str
) -> None:
    """A subclass that overrides ``__call__`` widens, and strict mode says so."""
    schema = call_overrides.PLACEMENTS[placement](
        call_overrides.build(base, call_overrides.overriding)
    )
    document = to_json_schema(schema)

    for value in call_overrides.VALUES:
        if _accepts(schema, value):
            assert _document_validates(document, value), value

    with pytest.raises(SchemaError):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
@pytest.mark.parametrize(("base", "placement"), call_overrides.CASES)
def test_a_subclass_that_keeps_its_call_renders_as_its_base(
    base: str, placement: str, *, strict: bool
) -> None:
    """A subclass that leaves ``__call__`` alone renders exactly as its base class."""
    extended = call_overrides.PLACEMENTS[placement](
        call_overrides.build(base, call_overrides.extending)
    )
    original = call_overrides.PLACEMENTS[placement](call_overrides.build(base))

    assert _rendered_or_refused(extended, strict=strict) == _rendered_or_refused(
        original, strict=strict
    )


@pytest.mark.parametrize("placement", ["document root", "mapping value"])
@pytest.mark.parametrize("base", call_overrides.BASES)
def test_a_custom_serializer_answers_for_a_subclass_with_its_own_call(
    base: str, placement: str
) -> None:
    """The caller's rendering of an overriding subclass is used, and is no widening."""
    node = call_overrides.build(base, call_overrides.overriding)
    answer = {"description": "rendered by the caller"}

    def serializer(candidate: object) -> object:
        """Render the overriding subclass, and defer on everything else."""
        return answer if candidate is node else UNSUPPORTED

    document = to_json_schema(
        call_overrides.PLACEMENTS[placement](node),
        strict=True,
        custom_serializer=serializer,
    )

    rendered = document if placement == "document root" else document["properties"]["k"]
    assert rendered == answer


@pytest.mark.parametrize("name", call_overrides.PIPELINES)
def test_the_parts_after_a_subclass_with_its_own_call_are_left_out(name: str) -> None:
    """What follows an override validates its unknown output, so it constrains nothing."""
    schema = call_overrides.PIPELINES[name]()
    document = to_json_schema(schema)

    for value in call_overrides.VALUES:
        if _accepts(schema, value):
            assert _document_validates(document, value), value

    with pytest.raises(SchemaError, match="with its own __call__"):
        to_json_schema(schema, strict=True)


def test_a_custom_serializer_answer_keeps_the_parts_after_an_override() -> None:
    """The caller's rendering of an overriding part is used, and what follows renders."""
    boxed = call_overrides.boxing(Range)(min=0)
    answer = {"description": "rendered by the caller"}

    def serializer(candidate: object) -> object:
        """Render the overriding part, and defer on everything else."""
        return answer if candidate is boxed else UNSUPPORTED

    document = to_json_schema(
        Schema(All(boxed, [int])), strict=True, custom_serializer=serializer
    )

    assert document == {**answer, "type": "array", "items": {"type": "integer"}}


class _EveryValueWhenTyped(_WhenType):
    """A typed wrapper whose own ``__call__`` accepts every value."""

    def __call__(self, value: object) -> object:
        """Accept whatever it is given, whatever its contents say."""
        return value


def test_a_typed_wrapper_subclass_with_its_own_call_is_not_its_contents() -> None:
    """The decoder's typed wrapper widens too when a subclass overrides ``__call__``."""
    schema = Schema(_EveryValueWhenTyped(str, Length(min=2)))

    assert to_json_schema(schema) == {}
    with pytest.raises(SchemaError, match="with its own __call__"):
        to_json_schema(schema, strict=True)


def test_the_override_check_asks_no_metaclass() -> None:
    """A caller's callable is inspected without running its metaclass's hooks."""

    class Guarded(type):
        """A metaclass that refuses to show a class's dictionary or MRO."""

        def __getattribute__(cls, name: str) -> object:
            """Raise for the two attributes a naive inspection would read."""
            if name in ("__dict__", "__mro__"):
                message = "not for you"
                raise RuntimeError(message)

            return super().__getattribute__(name)

    class Callable(metaclass=Guarded):
        """A plain callable with nothing of Probatio in it."""

        def __call__(self, value: object) -> object:
            """Hand the value back."""
            return value

    assert overridden_base(Callable()) is None


def test_the_override_check_trusts_only_a_plain_module_name() -> None:
    """A module name that is a ``str`` subclass is not asked what it starts with."""

    class Loud(str):
        """A string that refuses to be compared."""

        __slots__ = ()

        def startswith(self, *_args: object) -> bool:
            """Raise instead of answering."""
            message = "not for you"
            raise RuntimeError(message)

    class Callable:
        """A plain callable whose module name is such a string."""

        def __call__(self, value: object) -> object:
            """Hand the value back."""
            return value

    Callable.__module__ = Loud("elsewhere")

    assert overridden_base(Callable()) is None


_REQUIRED_SHAPE_KEYS = {
    "Required(str)": ({Required(str): int}, False),
    "Required(Extra)": ({Required(Extra): int}, False),
    "str under required": ({str: int}, True),
    "a callable under required": ({Coerce(str): int}, True),
}


@pytest.mark.parametrize(
    ("mapping", "required"), _REQUIRED_SHAPE_KEYS.values(), ids=_REQUIRED_SHAPE_KEYS
)
def test_a_required_key_matched_by_shape_is_a_widening(
    mapping: dict[object, object], *, required: bool
) -> None:
    """No keyword demands a property matching a shape, so strict refuses it."""
    schema = Schema(mapping, required=required)
    document = to_json_schema(schema)

    assert not _accepts(schema, {})
    assert _document_validates(document, {"z": 1}) is _accepts(schema, {"z": 1})

    with pytest.raises(SchemaError, match="matched by shape"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    "mapping",
    [
        {Extra: int},
        {Optional(str): int},
        {Remove(str): int},
        {Required(str, default=1): int},
    ],
    ids=["Extra", "Optional(str)", "Remove(str)", "Required(str) with a default"],
)
def test_a_shape_key_that_demands_nothing_stays_exact_under_required(
    mapping: dict[object, object],
) -> None:
    """The catch-all, a default, and the optional or removing markers demand no match."""
    schema = Schema(mapping, required=True)
    document = to_json_schema(schema, strict=True)

    for value in ({}, {"z": 1}, {"z": "s"}):
        assert _document_validates(document, value) is _accepts(schema, value)


def test_package_reexports_the_unsupported_sentinel() -> None:
    """The JSON Schema codec package still exposes the shared UNSUPPORTED sentinel."""
    assert codec_package.UNSUPPORTED is UNSUPPORTED


# A reference rendered under a ``not`` whose contents then widen: the ``not``
# opens, and the definition its reference was hoisted into has nobody left.
_ORPHANING = {
    "type": "object",
    "properties": {
        "a": {"$ref": "#/$defs/Pet"},
        "b": {"not": {"$ref": "#/$defs/Widens"}},
    },
    "$defs": {
        "Pet": {"type": "object", "properties": {"n": {"type": "string"}}},
        "Widens": {"type": "object", "properties": {"e": {"$ref": "#/$defs/Email"}}},
        "Email": {"type": "string", "format": "email"},
    },
}


def test_a_definition_nothing_refers_to_any_more_is_left_out() -> None:
    """The widened ``not`` takes its definition, and the one only it reached, along."""
    document = _round_trip(_ORPHANING)

    assert document["properties"]["b"] == {}
    assert list(document["$defs"]) == ["Pet"]


def test_leaving_out_an_orphan_makes_the_round_trip_a_fixed_point() -> None:
    """Encoding the decoded document again gives the same document back."""
    document = _round_trip(_ORPHANING)

    assert _round_trip(document) == document


def test_a_nested_self_under_a_widened_not_leaves_no_definition() -> None:
    """A ``Self`` scope hoisted under the ``not`` goes when the ``not`` opens."""
    schema = Schema({"a": _Not(Schema({Optional("n"): [Self], "e": Email()}))})

    assert "$defs" not in to_json_schema(schema)


def test_a_definition_reached_only_through_another_is_kept() -> None:
    """The walk follows a reference from one definition into the next."""
    document = _round_trip(
        {
            "type": "array",
            "items": {"$ref": "#/$defs/a"},
            "$defs": {
                "a": {"type": "array", "items": {"$ref": "#/$defs/b"}},
                "b": {"type": "string"},
            },
        }
    )

    assert set(document["$defs"]) == {"a", "b"}


def test_a_defs_entry_from_a_custom_serializer_is_never_left_out() -> None:
    """Nothing refers to it, but it is the serializer's, so it stays."""
    schema = Schema(All(_definitions_marker, from_json_schema(_ORPHANING)))

    document = to_json_schema(schema, custom_serializer=_claims_defs({"mine": {}}))

    assert list(document["$defs"]) == ["mine", "Pet"]


@pytest.mark.parametrize(
    "ref",
    ["#/$defs/Widens", "#/%24defs/Widens", "#/$defs/Wid%65ns", "#%2F$defs/Widens"],
)
def test_a_definition_a_custom_serializer_entry_refers_to_is_kept(ref: str) -> None:
    """The walk follows references out of the serializer's own entries, however spelled."""
    schema = Schema(All(_definitions_marker, from_json_schema(_ORPHANING)))
    serializer = _claims_defs({"mine": {"$ref": ref}})

    document = to_json_schema(schema, custom_serializer=serializer)

    assert set(document["$defs"]) == {"mine", "Pet", "Widens", "Email"}


@pytest.mark.parametrize("keyword", ["enum", "const", "default", "examples", "x-ref"])
def test_a_reference_inside_literal_data_keeps_no_definition(keyword: str) -> None:
    """A ``$ref`` written as a value is data, so the orphan it names still goes."""
    literal = {"$ref": "#/$defs/Widens"}
    value = [literal] if keyword in {"enum", "examples"} else literal
    schema = Schema(All(_definitions_marker, from_json_schema(_ORPHANING)))
    serializer = _claims_defs({"mine": {keyword: value}})

    document = to_json_schema(schema, custom_serializer=serializer)

    assert set(document["$defs"]) == {"mine", "Pet"}
    assert document["$defs"]["mine"] == {keyword: value}


def _drop_id_reject_rest(key: object) -> int:
    """A per-key extra policy: drop ``id``, reject every other unknown key."""
    return REMOVE_EXTRA if key == "id" else PREVENT_EXTRA


def test_a_callable_extra_renders_open_and_strict_refuses_it() -> None:
    """A callable policy renders open like ALLOW_EXTRA, a widening strict refuses."""
    schema = Schema({"a": int, "n": {"b": int}}, extra=_drop_id_reject_rest)
    document = to_json_schema(schema)

    assert document["additionalProperties"] is True
    assert document["properties"]["n"]["additionalProperties"] is True
    for value in ({"a": 1, "id": 2}, {"a": 1, "x": 2}, {"n": {"b": 1, "id": 2}}):
        if _accepts(schema, value):
            assert _document_validates(document, value)
    with pytest.raises(SchemaError, match="per-key extra= callable"):
        to_json_schema(schema, strict=True)


def test_a_callable_extra_no_name_reaches_is_exact() -> None:
    """With a key that takes every name the callable is never asked, so strict allows it."""
    document = to_json_schema(
        Schema({str: int}, extra=_drop_id_reject_rest), strict=True
    )

    assert document == to_json_schema(Schema({str: int}))


def test_a_part_after_a_callable_that_drops_keys_is_never_narrower() -> None:
    """A callable may drop keys, so the parts after it are not read as seeing the input."""
    schema = Schema(All({"x": int}, {"y": int}), extra=lambda _key: REMOVE_EXTRA)
    document = to_json_schema(schema)

    assert _accepts(schema, {"x": 1, "y": "bad"})
    assert _document_validates(document, {"x": 1, "y": "bad"})


def _strict_refusal(encode: Callable[[], object]) -> str | None:
    """Return the error a strict encoding raises, or None when it succeeds."""
    try:
        encode()
    except SchemaError as exc:
        return str(exc)
    return None


@pytest.mark.parametrize(
    "keys",
    [
        {Remove(Match("^x")): object, Forbidden(str): object},
        {Remove(Match("^x")): int, str: object},
        {Forbidden(str): object},
    ],
)
def test_a_callable_extra_behind_a_catch_all_is_exact(
    keys: dict[object, object],
) -> None:
    """A non-``Remove`` key that takes every name leaves the callable unasked.

    It then renders, and reports, exactly as ``ALLOW_EXTRA`` does: no widening of
    its own.
    """
    schema = Schema({"a": int, **keys}, extra=_drop_id_reject_rest)
    allowing = Schema({"a": int, **keys}, extra=ALLOW_EXTRA)
    document = to_json_schema(schema)

    assert document == to_json_schema(allowing)
    for value in (
        {"a": 1},
        {"a": 1, "id": 2},
        {"a": 1, "xb": 2},
        {"a": 1, "xb": "s"},
        {"b": 1},
    ):
        if _accepts(schema, value):
            assert _document_validates(document, value), value
    assert _strict_refusal(
        lambda: to_json_schema(schema, strict=True)
    ) == _strict_refusal(lambda: to_json_schema(allowing, strict=True))


def test_a_callable_extra_behind_a_catch_all_remove_is_a_widening() -> None:
    """A ``Remove`` that takes every name passes on what it refuses, and the callable sees it."""
    schema = Schema({"a": int, Remove(str): int}, extra=_drop_id_reject_rest)

    with pytest.raises(SchemaError, match="per-key extra= callable"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (All(dict), {"type": "object"}),
        (All(dict, Length(min=1)), {"type": "object", "minProperties": 1}),
        (All(Length(min=1), dict), {"type": "object", "minProperties": 1}),
        (All(dict, int), {"allOf": [{"type": "object"}, {"type": "integer"}]}),
        (
            All(dict, Range(min=1)),
            {"allOf": [{"type": "object"}, {"type": "number", "minimum": 1}]},
        ),
    ],
    ids=[
        "alone",
        "before a length",
        "after a length",
        "beside an integer",
        "beside a range",
    ],
)
def test_a_dict_part_types_the_all(node: object, expected: object) -> None:
    """A ``dict`` part is the object it says, as ``to_openapi`` renders it too."""
    assert to_json_schema(Schema(node), strict=True) == expected


def _described_coerce(value: object) -> int:
    """Convert a value to an integer, described to the encoders as ``Coerce(int)``."""
    return int(value)  # type: ignore[call-overload]


_described_coerce.__probatio_encode_as__ = Coerce(int)  # type: ignore[attr-defined]


# An ``All`` with a converter after another part, what it renders as, and values
# to try. The converter and every part after it are left out.
_CONVERTER_AFTER_A_PART = {
    "Coerce(int) after str": (
        All(str, Coerce(int)),
        {"type": "string"},
        ["8080", "x", 8080, None],
    ),
    "Coerce(dict) after list": (
        All(list, Coerce(dict)),
        {"type": "array"},
        [[("a", 1)], [1], {"a": 1}, "ab"],
    ),
    "in a Msg": (
        All(str, Msg(Coerce(int), "not a number")),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "first in a nested All": (
        All(str, All(Coerce(int), Range(min=1))),
        {"type": "string"},
        ["8080", "0", "x", 8080],
    ),
    "described": (
        All(str, _described_coerce),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "with parts after it": (
        All(str, Length(min=2), Coerce(int), Range(min=1)),
        {"type": "string", "minLength": 2},
        ["8080", "0", "1", 8080],
    ),
    "in a Schema": (
        All(str, Schema(Coerce(int))),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "inside a first part in a Schema": (
        All(Schema(All(str, Coerce(int))), int),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "inside a first part": (
        All(All(str, Coerce(int)), int),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "inside a first part in a Msg": (
        All(Msg(All(str, Coerce(int)), "bad"), int),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "in an Any branch of a first part": (
        All(Any(Coerce(int), str), int),
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        ["8", "x", 8],
    ),
    "in an Any branch of a later part": (
        All(str, Any(Coerce(int), str), int),
        {"type": "string"},
        ["8", "x", 8],
    ),
    "in an Any branch beside a float": (
        All(str, Any(Coerce(int), float)),
        {"type": "string"},
        ["8", "x", 8.5],
    ),
    "in a Maybe of a later part": (
        All(str, Maybe(Coerce(int))),
        {"type": "string"},
        ["8", "x", None],
    ),
    "in a Union branch": (
        All(Union(Coerce(int), str), int),
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        ["8", "x", 8],
    ),
    "in a SomeOf branch": (
        All(SomeOf([Coerce(int), str], min_valid=1), int),
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        ["8", "x", 8],
    ),
    "inside a later part": (
        All(str, All(str, Length(min=2), Coerce(int)), Range(min=1)),
        {"type": "string", "minLength": 2},
        ["8080", "0", "1", 8080],
    ),
    "first in a nested All after a type": (
        All(str, All(object, Coerce(int))),
        {"type": "string"},
        ["8", "x", 8],
    ),
    "first in a nested All after a bound": (
        All(str, All(Length(), Coerce(int))),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "first in a nested All after an empty All": (
        All(str, All(All(), Coerce(int))),
        {"type": "string"},
        ["8", "x", 8],
    ),
    "first in a nested All in an Any branch": (
        All(str, Any(All(Length(), Coerce(int)), float)),
        {"type": "string", "anyOf": [{}, {"type": "number"}]},
        ["8", "x", 8, 8.5],
    ),
}


@pytest.mark.parametrize(
    ("node", "expected", "values"),
    _CONVERTER_AFTER_A_PART.values(),
    ids=list(_CONVERTER_AFTER_A_PART),
)
def test_a_converter_after_another_part_ends_the_all(
    node: object, expected: object, values: list[object]
) -> None:
    """The parts before the converter render, every accepted value passes, strict refuses."""
    schema = Schema(node)
    document = to_json_schema(schema)

    assert document == expected
    for value in values:
        if _accepts(schema, value):
            assert _document_validates(document, value), value
    with pytest.raises(SchemaError, match="a converter after another part"):
        to_json_schema(schema, strict=True)


def test_a_converter_after_a_leading_ensure_list_ends_the_all() -> None:
    """The leading ``EnsureList`` is a part before the converter, so the converter is cut."""
    schema = Schema(All(EnsureList(str), Coerce(tuple)))

    assert to_json_schema(schema) == to_json_schema(Schema(EnsureList(str)))
    with pytest.raises(SchemaError, match="a converter after another part"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (All(Coerce(int), Range(min=1)), {"type": "integer", "minimum": 1}),
        (All(Coerce(dict), dict), {"type": "object"}),
        (All(Msg(Coerce(int), "bad"), Range(min=1)), {"type": "integer", "minimum": 1}),
        (All(Coerce(int)), {"type": "integer"}),
        (
            All(All(Coerce(int), Range(min=1)), Range(max=9)),
            {"type": "integer", "minimum": 1, "maximum": 9},
        ),
    ],
    ids=[
        "before a range",
        "before a dict",
        "in a Msg",
        "alone",
        "first in a first part",
    ],
)
def test_a_converter_first_renders_its_target(node: object, expected: object) -> None:
    """A converter that sees the input renders its target and the parts after it."""
    assert to_json_schema(Schema(node), strict=True) == expected


@pytest.mark.parametrize(
    "node",
    [
        All(Any(None, str), Length(min=1)),
        All(Maybe(str), Length(max=3)),
        All(Maybe(Coerce(int)), Maybe(Range(min=1))),
    ],
    ids=["Any with None", "Maybe", "Maybe(Coerce(int)) first"],
)
def test_branches_without_a_late_converter_cut_nothing(node: object) -> None:
    """Branches with no converter, or a ``Maybe`` converting first, render in full."""
    document = to_json_schema(Schema(node), strict=True)

    assert len(document["allOf"]) == 2


def test_a_plain_callable_after_a_part_is_no_converter() -> None:
    """A callable the encoders know nothing about hands its value on, so nothing is cut."""

    def string(value: str) -> str:
        """Pass a string on, the way Home Assistant's ``cv.string`` does."""
        return str(value)

    schema = Schema(All(str, string))
    with pytest.raises(SchemaError) as refused:
        to_json_schema(schema, strict=True)

    assert to_json_schema(schema) == {"type": "string"}
    assert "a converter after another part" not in str(refused.value)


def test_a_custom_answer_for_a_converter_part_stays() -> None:
    """A serializer's answer for the converter is its rendering, so nothing is cut."""

    def serializer(node: object) -> object:
        """Render a Coerce(int) as the digit strings it takes."""
        if isinstance(node, Coerce):
            return {"type": "string", "pattern": "^[0-9]+$"}
        return UNSUPPORTED

    document = to_json_schema(
        Schema(All(str, Coerce(int))), custom_serializer=serializer, strict=True
    )

    assert document == {"type": "string", "pattern": "^[0-9]+$"}


def test_a_unique_after_a_part_converting_inside_is_left_out() -> None:
    """A ``Unique`` after a part that converts inside it sees what the document never does."""
    schema = Schema(All(All([str], Coerce(list)), Unique()))

    assert to_json_schema(schema) == {"type": "array", "items": {"type": "string"}}
    with pytest.raises(SchemaError, match="a converter after another part"):
        to_json_schema(schema, strict=True)


def _digits_serializer() -> tuple[Callable[[object], object], list[object]]:
    """Return a serializer that renders a ``Coerce`` as digit strings, and its log.

    The log holds every node the serializer was offered, so a test can check
    that none was offered twice.
    """
    offered: list[object] = []

    def serializer(node: object) -> object:
        """Render a Coerce as the digit strings it takes; defer on anything else."""
        offered.append(node)
        if isinstance(node, Coerce):
            return {"type": "string", "pattern": "^[0-9]+$"}
        return UNSUPPORTED

    return serializer, offered


def _offered_once(offered: list[object]) -> bool:
    """Whether no node was offered to the serializer twice."""
    return len({id(node) for node in offered}) == len(offered)


@pytest.mark.parametrize(
    "node",
    [
        All(str, Coerce(int)),
        All(str, Msg(Coerce(int), "bad")),
        All(str, All(Coerce(int))),
        All(str, _described_coerce),
    ],
    ids=["bare", "in a Msg", "in a nested All", "described"],
)
@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_on_the_way_to_a_converter_stays(
    node: object, *, strict: bool
) -> None:
    """A claim anywhere on the way to the converter stands, asked once, and nothing is cut."""
    serializer, offered = _digits_serializer()

    document = to_json_schema(Schema(node), custom_serializer=serializer, strict=strict)

    assert document == {"type": "string", "pattern": "^[0-9]+$"}
    assert _offered_once(offered)


@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_for_a_schema_wrapping_a_converter_stays(
    *, strict: bool
) -> None:
    """A claimed ``Schema`` around the converter keeps its answer, asked once."""
    wrapper = Schema(Coerce(int))
    offered: list[object] = []

    def serializer(node: object) -> object:
        """Render the wrapper as the digit strings it takes; defer on anything else."""
        offered.append(node)
        if node is wrapper:
            return {"type": "string", "pattern": "^[0-9]+$"}
        return UNSUPPORTED

    document = to_json_schema(
        Schema(All(str, wrapper)), custom_serializer=serializer, strict=strict
    )

    assert document == {"type": "string", "pattern": "^[0-9]+$"}
    assert _offered_once(offered)


@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_for_a_converter_branch_stays(*, strict: bool) -> None:
    """A claimed converter branch of a SomeOf keeps its answer, asked once."""
    serializer, offered = _digits_serializer()
    schema = Schema(SomeOf([str, Coerce(int)], min_valid=2))

    document = to_json_schema(schema, custom_serializer=serializer, strict=strict)

    assert document == {
        "allOf": [{"type": "string"}, {"type": "string", "pattern": "^[0-9]+$"}]
    }
    assert _offered_once(offered)


def test_a_branch_converting_inside_ends_a_someof_after_it() -> None:
    """A branch that converts inside renders, and the branches after it are left out."""
    schema = Schema(SomeOf([All(str, Coerce(int)), int], min_valid=2))
    document = to_json_schema(schema)

    assert document == {"allOf": [{"type": "string"}]}
    assert _accepts(schema, "8080")
    assert _document_validates(document, "8080")
    with pytest.raises(SchemaError, match="a converter after another"):
        to_json_schema(schema, strict=True)


def test_a_converter_branch_after_another_ends_a_someof() -> None:
    """When every branch passes in turn, a converter after another one ends the allOf."""
    schema = Schema(SomeOf([str, Coerce(int)], min_valid=2))
    document = to_json_schema(schema)

    assert document == {"allOf": [{"type": "string"}]}
    assert _accepts(schema, "8080")
    assert _document_validates(document, "8080")
    with pytest.raises(SchemaError, match="a converter after another branch"):
        to_json_schema(schema, strict=True)


def test_a_converter_branch_before_dropped_keys_ends_a_someof_first() -> None:
    """The earlier of a converter and a branch that drops keys decides where it ends."""
    schema = Schema(
        SomeOf([dict, Coerce(dict), {"x": int}, {"y": int}], min_valid=4),
        extra=REMOVE_EXTRA,
    )

    assert to_json_schema(schema) == {"allOf": [{"type": "object"}]}
    with pytest.raises(SchemaError, match="a converter after another branch"):
        to_json_schema(schema, strict=True)


def test_a_converter_branch_first_in_a_someof_renders_its_target() -> None:
    """A converter as the first branch sees the input, so every branch renders."""
    schema = Schema(SomeOf([Coerce(int), int], min_valid=2))

    assert to_json_schema(schema, strict=True) == {
        "allOf": [{"type": "integer"}, {"type": "integer"}]
    }


def _passes_on(value: object) -> object:
    """Hand the value on unchanged, like an unannotated Home Assistant helper."""
    return value


# An ``All`` with a converter in a list item or mapping value of a part after
# another one, what it renders as, and values to try. The part and every part
# after it are left out, as for a converter in the part itself.
_CONTAINER_CONVERTER_CUTS = {
    "list item after a list": (
        All([str], [Coerce(int)]),
        {"type": "array", "items": {"type": "string"}},
        [["8"], ["x"], [8], []],
    ),
    "mapping value after a mapping": (
        All({"a": str}, {"a": Coerce(int)}),
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "additionalProperties": False,
        },
        [{"a": "8"}, {"a": "x"}, {"a": 8}, {}],
    ),
    "list item with a length after it": (
        All(list, [Coerce(int)], Length(min=1)),
        {"type": "array"},
        [["8"], [], [8], "8"],
    ),
    "list item after a list of several": (
        All([str, int], [Coerce(int)]),
        {
            "type": "array",
            "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        },
        [["8", 8], ["x"], []],
    ),
    "list of several with a converter first": (
        All([Coerce(int), str], [int]),
        {
            "type": "array",
            "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        },
        [["8"], ["x"], [8]],
    ),
    "nested list item": (
        All([[str]], [[Coerce(int)]]),
        {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
        [[["8"]], [["x"]], [[8]]],
    ),
    "list item converting inside": (
        All([All(str, Coerce(int))], [int]),
        {"type": "array", "items": {"type": "string"}},
        [["8"], ["x"], [8]],
    ),
    "value of a type key": (
        All({str: str}, {str: Coerce(int)}),
        {
            "type": "object",
            "properties": {},
            "additionalProperties": {"type": "string"},
        },
        [{"a": "8"}, {"a": "x"}, {"a": 8}],
    ),
    "list item converting after a part that renders nothing": (
        All([str], [All(All(), Coerce(int))]),
        {"type": "array", "items": {"type": "string"}},
        [["8"], ["x"], [8]],
    ),
}


@pytest.mark.parametrize(
    ("node", "expected", "values"),
    _CONTAINER_CONVERTER_CUTS.values(),
    ids=list(_CONTAINER_CONVERTER_CUTS),
)
def test_a_converter_in_a_container_part_ends_the_all(
    node: object, expected: object, values: list[object]
) -> None:
    """The parts before the container render, every accepted value passes, strict refuses."""
    schema = Schema(node)
    document = to_json_schema(schema)

    assert document == expected
    for value in values:
        if _accepts(schema, value):
            assert _document_validates(document, value), value
    with pytest.raises(SchemaError, match="a converter after another part"):
        to_json_schema(schema, strict=True)


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (All([Coerce(int)], [int]), {"type": "array", "items": {"type": "integer"}}),
        (
            All([Coerce(int)], Length(min=1)),
            {"type": "array", "items": {"type": "integer"}, "minItems": 1},
        ),
        (
            All({"a": Coerce(int)}, {"a": int}),
            {
                "type": "object",
                "properties": {"a": {"type": "integer"}},
                "additionalProperties": False,
            },
        ),
    ],
    ids=["list before a list", "list before a length", "mapping before a mapping"],
)
def test_a_container_converting_first_renders_its_target(
    node: object, expected: object
) -> None:
    """A first container whose items convert first renders its target and what follows."""
    assert to_json_schema(Schema(node), strict=True) == expected


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            All(_passes_on, [Coerce(int)]),
            {"type": "array", "items": {"type": "integer"}},
        ),
        (
            All(_passes_on, [Schema({"x": Coerce(int)})]),
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"x": {"type": "integer"}},
                    "additionalProperties": False,
                },
            },
        ),
        (All(_passes_on, Coerce(int)), {"type": "integer"}),
    ],
    ids=["list after a callable", "nested Schema after a callable", "bare"],
)
def test_a_converter_after_an_unknown_callable_still_sees_the_input(
    node: object, expected: object
) -> None:
    """A callable taken to pass its value on describes nothing, so nothing is cut."""
    schema = Schema(node)
    with pytest.raises(SchemaError) as refused:
        to_json_schema(schema, strict=True)

    assert to_json_schema(schema) == expected
    assert "a converter after another part" not in str(refused.value)


def test_a_key_that_converts_the_name_ends_the_all() -> None:
    """Names a key converts may collide, so a length after that mapping is left out."""
    schema = Schema(All({Coerce(int): str}, Length(min=1)))
    document = to_json_schema(schema)

    assert document == {
        "type": "object",
        "properties": {},
        "additionalProperties": {"type": "string"},
    }
    for value in ({"1": "a", "01": "b"}, {"1": "a"}, {}):
        if _accepts(schema, value):
            assert _document_validates(document, value), value


@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_for_a_converter_in_a_container_stays(*, strict: bool) -> None:
    """A claimed converter inside a container part is the caller's, asked once."""
    serializer, offered = _digits_serializer()

    document = to_json_schema(
        Schema(All([str], [Coerce(int)])), custom_serializer=serializer, strict=strict
    )

    assert document == {
        "allOf": [
            {"type": "array", "items": {"type": "string"}},
            {"type": "array", "items": {"type": "string", "pattern": "^[0-9]+$"}},
        ]
    }
    assert _offered_once(offered)


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            All(str, All(object, Coerce(int))),
            {"type": "string", "pattern": "^[0-9]+$"},
        ),
        (
            All([str], [All(All(), Coerce(int))]),
            {
                "allOf": [
                    {"type": "array", "items": {"type": "string"}},
                    {
                        "type": "array",
                        "items": {"type": "string", "pattern": "^[0-9]+$"},
                    },
                ]
            },
        ),
    ],
    ids=["first in a nested All", "first in a nested All in a list"],
)
def test_a_custom_answer_for_a_converter_in_a_nested_all_stays(
    node: object, expected: object, *, strict: bool
) -> None:
    """A claimed converter a nested All would cut is the caller's, asked once."""
    serializer, offered = _digits_serializer()

    document = to_json_schema(Schema(node), custom_serializer=serializer, strict=strict)

    assert document == expected
    assert _offered_once(offered)


def test_a_converter_after_a_bound_at_the_root_renders_its_target() -> None:
    """A bare length bound describes nothing, so the converter after it still sees the input."""
    schema = Schema(All(Length(), Coerce(int)))

    assert to_json_schema(schema, strict=True) == {"type": "integer"}


@pytest.mark.parametrize("strict", [False, True])
def test_a_converter_under_a_forbidden_key_is_never_reached(*, strict: bool) -> None:
    """The value of a forbidden key is never validated, so it cuts nothing."""
    schema = Schema(All(dict, {Forbidden("x"): Coerce(int)}))
    document = to_json_schema(schema, strict=strict)

    assert document == {
        "type": "object",
        "properties": {"x": False},
        "additionalProperties": False,
    }
    for value in ({}, {"x": "8"}, {"y": 1}):
        assert _document_validates(document, value) is _accepts(schema, value), value
