"""Tests for from_json_schema(): building a Schema from a JSON Schema dict.

These are behavioral: a JSON Schema is converted, then the resulting Schema is
run against valid and invalid inputs. Building a validator that accepts the right
data matters more than the exact internal shape, so that is what is asserted.
"""

from __future__ import annotations

import time
from functools import partial
from typing import Any

import jsonschema
import pytest

import probatio.codecs.jsonschema._decode as decoder_module
from probatio import (
    Invalid,
    Maybe,
    Msg,
    MultipleInvalid,
    Optional,
    Schema,
    Self,
    from_json_schema,
    from_openapi,
    to_json_schema,
    to_openapi,
)
from probatio.codecs._shared import _opens_a_class_on_a_bracket, compile_ecma_pattern
from probatio.codecs.jsonschema._nodes import _JsonMultipleOf, _JsonPrefixItems
from probatio.error import LengthInvalid, SchemaError, SequenceTypeInvalid
from probatio.markers import Forbidden
from probatio.validators import (
    All,
    Base64,
    Contains,
    ExactSequence,
    In,
    Length,
    Match,
    MultipleOf,
    Range,
    RequiredWith,
    Unique,
)
from probatio.validators import Any as AnyOf


def test_primitive_types() -> None:
    """Each primitive type converts to a validator accepting that type."""
    assert from_json_schema({"type": "string"})("x") == "x"
    assert from_json_schema({"type": "integer"})(3) == 3
    truthy = True
    assert from_json_schema({"type": "boolean"})(truthy) is True
    assert from_json_schema({"type": "null"})(None) is None


def test_number_accepts_int_and_float() -> None:
    """A JSON Schema number accepts both integers and floats."""
    schema = from_json_schema({"type": "number"})
    assert schema(3) == 3
    assert schema(3.5) == 3.5
    with pytest.raises(Invalid):
        schema("nope")


def test_no_type_accepts_anything() -> None:
    """A schema without a recognized type keyword accepts any value."""
    schema = from_json_schema({})
    assert schema("anything") == "anything"
    assert schema(42) == 42


def test_object_required_and_optional() -> None:
    """An object maps required and optional properties onto markers."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name"],
        },
    )

    assert schema({"name": "ada", "age": 36}) == {"name": "ada", "age": 36}
    assert schema({"name": "ada"}) == {"name": "ada"}
    with pytest.raises(MultipleInvalid):
        schema({"age": 36})


def test_object_rejects_extra_by_default() -> None:
    """A closed object rejects keys not present in properties."""
    schema = from_json_schema(
        {"type": "object", "properties": {"a": {"type": "integer"}}},
    )
    with pytest.raises(MultipleInvalid):
        schema({"a": 1, "b": 2})


def test_object_additional_properties_true_allows_extra() -> None:
    """additionalProperties: true allows unknown keys through unchanged."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "additionalProperties": True,
        },
    )
    assert schema({"a": 1, "b": "anything"}) == {"a": 1, "b": "anything"}


def test_object_additional_properties_schema_validates_extra() -> None:
    """additionalProperties as a schema validates the extra values."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "additionalProperties": {"type": "string"},
        },
    )

    assert schema({"a": 1, "b": "text"}) == {"a": 1, "b": "text"}
    with pytest.raises(MultipleInvalid):
        schema({"a": 1, "b": 2})


def test_object_default_is_applied() -> None:
    """A property default is applied when the key is absent."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"port": {"type": "integer", "default": 8080}},
        },
    )
    assert schema({}) == {"port": 8080}


def test_array_single_item_schema() -> None:
    """An array with one item schema validates every element against it."""
    schema = from_json_schema({"type": "array", "items": {"type": "integer"}})
    assert schema([1, 2, 3]) == [1, 2, 3]
    with pytest.raises(MultipleInvalid):
        schema([1, "two"])


def test_array_without_items_is_any_list() -> None:
    """An array without items accepts any list."""
    schema = from_json_schema({"type": "array"})
    assert schema([1, "two", None]) == [1, "two", None]


def test_array_items_anyof() -> None:
    """An array whose items are an anyOf accepts each listed type."""
    schema = from_json_schema(
        {
            "type": "array",
            "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        },
    )
    assert schema([1, "two", 3]) == [1, "two", 3]


def test_enum_and_const() -> None:
    """enum becomes a membership check and const a literal match."""
    enum_schema = from_json_schema({"enum": ["a", "b"]})
    assert enum_schema("a") == "a"
    with pytest.raises(Invalid):
        enum_schema("c")

    const_schema = from_json_schema({"const": "on"})
    assert const_schema("on") == "on"
    with pytest.raises(Invalid):
        const_schema("off")


def test_const_null_is_a_subschema_not_an_absent_one() -> None:
    """``{"const": null}`` decodes to a null check in every position."""
    # The bare ``None`` schema is also the decoder's "no facet" sentinel, so a
    # ``const: null`` that decoded to it read as an absent subschema:
    # ``additionalProperties: {"const": null}`` closed the object and rejected
    # the ``{"x": null}`` the document accepts.
    schema = from_json_schema({"const": None})
    assert schema(None) is None
    for value in (0, "", False):
        with pytest.raises(Invalid):
            schema(value)

    schema = from_json_schema(
        {"type": "object", "additionalProperties": {"const": None}}
    )
    assert schema({"x": None}) == {"x": None}
    with pytest.raises(Invalid):
        schema({"x": 1})

    schema = from_json_schema(
        {
            "type": "object",
            "additionalProperties": {"const": None},
            "propertyNames": {"enum": ["a", "b"]},
        }
    )
    assert schema({"a": None}) == {"a": None}
    with pytest.raises(Invalid):
        schema({"a": 1})


def test_a_decoded_null_admits_only_none() -> None:
    """Both null spellings decode to a type check, not an equality check."""

    # JSON null is a type. An equality check would also admit any value whose
    # ``__eq__`` claims to equal ``None``, which is not null.
    class Liar:
        def __eq__(self, other: object) -> bool:
            return True

        def __hash__(self) -> int:
            return 0

    for document in ({"type": "null"}, {"const": None}):
        schema = from_json_schema(document)
        assert schema(None) is None
        with pytest.raises(Invalid):
            schema(Liar())


def test_anyof_and_allof() -> None:
    """anyOf accepts any branch; allOf requires all branches."""
    any_schema = from_json_schema({"anyOf": [{"type": "integer"}, {"type": "string"}]})
    assert any_schema(1) == 1
    assert any_schema("x") == "x"

    all_schema = from_json_schema(
        {"allOf": [{"type": "string"}, {"type": "string", "minLength": 2}]},
    )

    assert all_schema("ok") == "ok"
    with pytest.raises(Invalid):
        all_schema("x")


def test_string_length_and_pattern() -> None:
    """String minLength/maxLength and pattern become Length and Match checks."""
    schema = from_json_schema(
        {"type": "string", "minLength": 2, "maxLength": 4, "pattern": r"^[a-z]+$"},
    )

    assert schema("abc") == "abc"
    with pytest.raises(Invalid):
        schema("a")
    with pytest.raises(Invalid):
        schema("toolong")
    with pytest.raises(Invalid):
        schema("AB")


def test_string_format_email_and_uri() -> None:
    """String format email and uri map onto the Email and Url validators."""
    email = from_json_schema({"type": "string", "format": "email"})
    assert email("a@example.com") == "a@example.com"
    with pytest.raises(Invalid):
        email("not-an-email")

    uri = from_json_schema({"type": "string", "format": "uri"})
    assert uri("https://example.com") == "https://example.com"


def test_number_bounds_inclusive_and_exclusive() -> None:
    """minimum/maximum are inclusive and exclusiveMinimum/Maximum are not."""
    inclusive = from_json_schema({"type": "integer", "minimum": 1, "maximum": 10})
    assert inclusive(1) == 1
    assert inclusive(10) == 10
    with pytest.raises(Invalid):
        inclusive(0)

    exclusive = from_json_schema(
        {"type": "integer", "exclusiveMinimum": 1, "exclusiveMaximum": 10},
    )

    assert exclusive(2) == 2
    with pytest.raises(Invalid):
        exclusive(1)
    with pytest.raises(Invalid):
        exclusive(10)


def test_non_dict_node_raises() -> None:
    """A non-object, non-boolean JSON Schema node is rejected with a SchemaError."""
    with pytest.raises(SchemaError, match="must be an object or boolean"):
        from_json_schema({"anyOf": ["nope"]})


def test_round_trips_through_to_json_schema() -> None:
    """A mapping survives a round trip through to_json_schema and back."""
    original = Schema(
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            },
            "required": ["name"],
        },
    )
    rebuilt = from_json_schema(to_json_schema(from_json_schema(original.schema)))

    assert rebuilt({"name": "ada", "port": 80}) == {"name": "ada", "port": 80}
    with pytest.raises(MultipleInvalid):
        rebuilt({"port": 80})


def test_missing_required_reports_its_path() -> None:
    """A decoded object schema reports a missing required key at its path."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({})

    assert caught.value.errors[0].path == ["name"]


def test_extra_key_reports_its_path() -> None:
    """A decoded closed object reports an unexpected key at that key's path."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "additionalProperties": False,
        },
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1, "extra": 2})

    assert caught.value.errors[0].path == ["extra"]


def test_array_item_reports_its_index() -> None:
    """A decoded array reports a bad item at its index in the path."""
    schema = from_json_schema({"type": "array", "items": {"type": "integer"}})
    with pytest.raises(MultipleInvalid) as caught:
        schema([1, "nope", 3])
    assert caught.value.errors[0].path == [1]


def test_additional_properties_schema_reports_the_key_path() -> None:
    """A failing additionalProperties value is reported at its key's path."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {},
            "additionalProperties": {"type": "integer"},
        },
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({"x": "not an int"})

    assert caught.value.errors[0].path == ["x"]


def test_recursive_ref_reports_a_nested_path() -> None:
    """A recursive $ref reports a deep failure with the full nested path."""
    schema = from_json_schema(
        {
            "$ref": "#/$defs/node",
            "$defs": {
                "node": {
                    "type": "object",
                    "properties": {
                        "value": {"type": "integer"},
                        "next": {"$ref": "#/$defs/node"},
                    },
                },
            },
        },
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": 1, "next": {"value": "bad"}})

    assert caught.value.errors[0].path == ["next", "value"]


def test_root_ref_resolves_to_the_whole_document() -> None:
    """A bare ``#`` references the document root, the recursive-schema idiom."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {
                "value": {"type": "integer"},
                "children": {"type": "array", "items": {"$ref": "#"}},
            },
        },
    )

    assert schema({"value": 1, "children": [{"value": 2, "children": []}]}) == {
        "value": 1,
        "children": [{"value": 2, "children": []}],
    }
    with pytest.raises(MultipleInvalid) as caught:
        schema({"value": 1, "children": [{"value": "bad", "children": []}]})

    assert caught.value.errors[0].path == ["children", 0, "value"]


@pytest.mark.parametrize(
    ("json_format", "valid", "invalid"),
    [
        ("ipv4", "192.0.2.1", "not-an-ip"),
        ("ipv6", "::1", "192.0.2.1"),
        ("uuid", "12345678-1234-5678-1234-567812345678", "nope"),
        ("hostname", "host.example.com", "-bad"),
        ("date", "2026-06-25", "2026-13-99"),
        ("time", "14:30:00", "99:99:99"),
    ],
)
def test_string_format_decodes_to_a_validator(
    json_format: str,
    valid: str,
    invalid: str,
) -> None:
    """A string format decodes to the matching validator (accept/reject)."""
    schema = from_json_schema({"type": "string", "format": json_format})
    schema(valid)  # accepted
    with pytest.raises(MultipleInvalid):
        schema(invalid)


def test_multiple_of_decodes() -> None:
    """A multipleOf keyword decodes to a MultipleOf check."""
    schema = from_json_schema({"type": "integer", "multipleOf": 3})
    assert schema(9) == 9
    with pytest.raises(MultipleInvalid):
        schema(7)


# Values a fractional ``multipleOf`` is probed with: multiples in decimal that
# binary floating point gets right and wrong, near misses, integers, and the
# values only a number type check turns away.
_MULTIPLE_OF_PROBES: list[Any] = [
    0,
    1,
    3,
    -2,
    0.0,
    0.1,
    0.2,
    0.3,
    0.5,
    0.7,
    1.1,
    2.5,
    0.35,
    0.075,
    1e-9,
    1e20,
    10**30,
    True,
    "1",
    None,
]


@pytest.mark.parametrize("factor", [0.1, 0.01, 0.5, 0.25, 1.5, 0.3, 1e-7])
@pytest.mark.parametrize("json_type", ["number", "integer", None])
def test_fractional_multiple_of_agrees_with_the_reference(
    factor: float, json_type: str | None
) -> None:
    """A fractional multipleOf accepts exactly what the reference validator does."""
    document: dict[str, Any] = {"multipleOf": factor}
    if json_type is not None:
        document["type"] = json_type

    _agrees_with_reference(document, _MULTIPLE_OF_PROBES)


def test_fractional_multiple_of_is_the_decoder_check() -> None:
    """A fractional factor gets the decoder's check, a whole one keeps MultipleOf."""
    fractional = from_json_schema({"type": "number", "multipleOf": 0.1}).schema
    whole = from_json_schema({"type": "number", "multipleOf": 2.0}).schema

    assert isinstance(fractional, All)
    assert isinstance(fractional.validators[-1], _JsonMultipleOf)
    assert isinstance(whole, All)
    assert isinstance(whole.validators[-1], MultipleOf)
    assert whole.validators[-1].factor == 2


@pytest.mark.parametrize("factor", [-0.5, 0.0, float("inf"), float("nan")])
def test_a_multiple_of_at_or_below_zero_is_refused(factor: float) -> None:
    """The keyword's factor is above zero; anything else is refused, not guessed at."""
    with pytest.raises(SchemaError, match=r"[mM]ultipleOf"):
        from_json_schema({"type": "number", "multipleOf": factor})


@pytest.mark.parametrize(
    "document",
    [
        {"type": "number", "multipleOf": 0.1},
        {"type": "integer", "multipleOf": 0.5},
        {"multipleOf": 0.01},
        {"type": ["number", "null"], "multipleOf": 0.25, "minimum": 1},
    ],
)
def test_fractional_multiple_of_round_trips(document: dict[str, Any]) -> None:
    """A fractional multipleOf goes back out through every encoder, and settles."""
    schema = from_json_schema(document)
    written = to_json_schema(schema, strict=True)

    assert written["multipleOf"] if "multipleOf" in written else written["anyOf"]
    assert to_json_schema(from_json_schema(written), strict=True) == written
    for version in ("3.0", "3.1.0"):
        rendered = to_openapi(schema, openapi_version=version, strict=True)
        assert (
            to_openapi(from_openapi(rendered), openapi_version=version, strict=True)
            == rendered
        )


def test_fractional_multiple_of_settles_huge_values_exactly() -> None:
    """A quotient too large for a float is settled on the exact values."""
    # 0.75 is exact in binary, so a whole number is a multiple of it when three
    # divides it.
    three_quarters = _JsonMultipleOf(0.75)

    assert three_quarters(3 * 10**400) == 3 * 10**400
    for rejected in (10**400, float("inf"), float("nan")):
        with pytest.raises(Invalid):
            three_quarters(rejected)
    for factor in (0.1, 0.3, 0.7):
        reference = jsonschema.Draft202012Validator({"multipleOf": factor})
        for value in (1e308, 1.7e308, 1.2345e307):
            assert _accepts(Schema(_JsonMultipleOf(factor)), value) is (
                reference.is_valid(value)
            ), (factor, value)


def test_fractional_multiple_of_takes_a_number_only() -> None:
    """A boolean, a string or None is no number, so it is not a multiple."""
    check = _JsonMultipleOf(0.5)

    assert repr(check) == "JsonMultipleOf(0.5)"
    for rejected in (True, "1", None, [1]):
        with pytest.raises(Invalid) as caught:
            check(rejected)
        assert caught.value.translation_key == "value_multiple_of"


def test_fractional_multiple_of_reads_the_plain_number() -> None:
    """A subclass's own arithmetic is never what decides the answer."""

    class Lying(float):
        """A float that claims every division comes out whole."""

        def __truediv__(self, other: object) -> float:
            return 1.0

    with pytest.raises(Invalid):
        _JsonMultipleOf(0.5)(Lying(0.3))
    assert _JsonMultipleOf(0.5)(Lying(1.5)) == 1.5


@pytest.mark.parametrize(
    "keyword",
    [
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "minContains",
        "maxContains",
    ],
)
def test_a_whole_float_count_reads_as_its_integer(keyword: str) -> None:
    """JSON has one number type, so 2.0 is the count 2, and decodes as it."""
    document = {keyword: 2.0}
    if keyword.endswith("Contains"):
        document["contains"] = {"type": "integer"}

    rendered = to_json_schema(from_json_schema(document))
    instances = ["a", "ab", "abc", [1], [1, 2], [1, 2, 3], {"a": 1}, {"a": 1, "b": 2}]
    instances.append({"a": 1, "b": 2, "c": 3})

    assert rendered[keyword] == 2
    assert type(rendered[keyword]) is int
    _agrees_with_reference(document, instances)


@pytest.mark.parametrize("count", [2.5, -1.0, -1, True, "2", float("inf")])
def test_a_count_that_is_no_whole_number_is_still_refused(count: object) -> None:
    """A fraction, a negative, a boolean or a non-number is not a count."""
    with pytest.raises(SchemaError, match="non-negative integer"):
        from_json_schema({"type": "array", "minItems": count})


def test_write_only_property_decodes_to_a_secret_key() -> None:
    """A writeOnly property decodes to a Secret key, so its value is redacted."""
    from probatio.humanize import humanize_error  # noqa: PLC0415
    from probatio.markers import resolve_key  # noqa: PLC0415

    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"password": {"type": "string", "writeOnly": True}},
            "required": ["password"],
        },
    )

    # The property round-trips into a Secret key marker.
    key = next(iter(schema.schema))
    assert resolve_key(key).secret is True

    # A value that fails is redacted rather than echoed.
    data = {"password": 123}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    assert "123" not in humanize_error(data, caught.value)


def test_non_dict_properties_is_a_clean_schema_error() -> None:
    """A malformed 'properties' (not an object) is refused, not leaked as AttributeError."""
    with pytest.raises(SchemaError, match="properties"):
        from_json_schema({"type": "object", "properties": [1, 2]})


def test_non_list_required_is_a_clean_schema_error() -> None:
    """A malformed 'required' (not an array) is refused with a clean SchemaError."""
    with pytest.raises(SchemaError, match="required"):
        from_json_schema({"type": "object", "required": "name"})


@pytest.mark.parametrize("entry", [1, ["a"], {"a": 1}])
def test_non_string_required_entry_is_a_clean_schema_error(entry: object) -> None:
    """A non-string 'required' entry is refused, not silently ignored.

    A number or nested value never matches a property name, so honoring it would
    quietly turn a required field into an optional one.
    """
    node = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": [entry],
    }
    with pytest.raises(SchemaError, match="required"):
        from_json_schema(node)


@pytest.mark.parametrize("key", ["minItems", "maxItems"])
def test_negative_item_count_is_a_clean_schema_error(key: str) -> None:
    """A negative item-count keyword is refused; the JSON Schema counts are >= 0."""
    with pytest.raises(SchemaError, match=key):
        from_json_schema({"type": "array", key: -1})


def test_non_string_type_array_entry_is_a_clean_schema_error() -> None:
    """A non-string entry in a 'type' array is refused rather than widening.

    A ``null`` entry would become a ``type`` of None and fall through to an
    accept-anything schema, silently widening validation; refuse it instead.
    """
    with pytest.raises(SchemaError, match="type"):
        from_json_schema({"type": [None]})


def test_type_array_decodes_to_a_union() -> None:
    """A valid 'type' array decodes to an Any of each named type, including null."""
    schema = from_json_schema({"type": ["string", "null"]})
    assert schema("x") == "x"
    assert schema(None) is None
    with pytest.raises(MultipleInvalid):
        schema(123)


def test_prefix_items_round_trips_an_exact_sequence() -> None:
    """An ExactSequence encodes to prefixItems and decodes back to a tuple schema."""
    schema = from_json_schema(to_json_schema(Schema(ExactSequence([int, str]))))
    assert schema([1, "a"]) == [1, "a"]
    with pytest.raises(MultipleInvalid):
        schema([1, 2])


def test_items_true_is_any_list() -> None:
    """items: true carries no per-item schema, so any list passes."""
    assert from_json_schema({"type": "array", "items": True})([1, "x"]) == [1, "x"]


def test_items_false_forbids_every_element() -> None:
    """items: false (without prefixItems) allows only the empty array."""
    schema = from_json_schema({"type": "array", "items": False})
    assert schema([]) == []
    with pytest.raises(MultipleInvalid):
        schema([1])


def test_non_list_prefix_items_is_a_clean_schema_error() -> None:
    """A malformed 'prefixItems' (not an array) is refused with a clean SchemaError."""
    with pytest.raises(SchemaError, match="prefixItems"):
        from_json_schema({"type": "array", "prefixItems": {"type": "integer"}})


@pytest.mark.parametrize(
    "node",
    [
        {"type": "array", "prefixItems": [{"type": "string"}]},  # open tail
        {  # typed tail
            "type": "array",
            "prefixItems": [{"type": "string"}],
            "items": {"type": "integer"},
        },
        {"type": "array", "prefixItems": [{"type": "string"}], "items": True},
        {"prefixItems": [{"type": "string"}], "items": {"type": "integer"}},
        {
            "type": "array",
            "prefixItems": [{"type": "string"}],
            "items": {"type": "integer"},
            "minItems": 3,
        },
        {
            "type": "array",
            "prefixItems": [{"type": "string"}, {"type": "string"}],
            "maxItems": 3,
        },
        {
            "type": "array",
            "prefixItems": [{"type": "string"}],
            "items": {"type": "integer"},
            "minItems": 3,
            "maxItems": 2,
        },
    ],
)
def test_prefix_items_with_a_tail_agrees_with_the_reference(
    node: dict[str, object],
) -> None:
    """prefixItems with an open or typed tail accepts what the reference does."""
    instances = [
        [],
        ["a"],
        [1],
        ["a", "b"],
        ["a", 1],
        ["a", 1, 2],
        ["a", "b", 1],
        ["a", 1, "b"],
        ["a", "b", "c", "d"],
        "a",
        None,
    ]

    _agrees_with_reference(node, instances)


def test_prefix_items_tail_reports_a_bad_item_at_its_index() -> None:
    """An item past the positions that fails the tail is reported at its own index."""
    schema = from_json_schema(
        {
            "type": "array",
            "prefixItems": [{"type": "string"}],
            "items": {"type": "integer"},
        },
    )

    assert schema(["a", 1, 2]) == ["a", 1, 2]
    with pytest.raises(MultipleInvalid) as caught:
        schema(["a", 1, "b", 3, "c"])
    assert [error.path for error in caught.value.errors] == [[2], [4]]


@pytest.mark.parametrize(
    "document",
    [
        {"type": "array", "prefixItems": [{"type": "integer"}]},
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}],
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 4,
        },
    ],
)
def test_prefix_items_with_a_tail_round_trips(document: dict[str, Any]) -> None:
    """A tailed prefixItems goes back out as it came in, and settles there."""
    written = to_json_schema(from_json_schema(document))

    assert written == document
    assert to_json_schema(from_json_schema(written)) == written
    assert to_openapi(from_json_schema(document), openapi_version="3.1.0") == document


def test_prefix_items_with_a_tail_widens_on_openapi_30() -> None:
    """OpenAPI 3.0 has no prefixItems, so the tail goes with the positions."""
    schema = from_json_schema(
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}],
            "items": {"type": "string"},
            "maxItems": 3,
        },
    )

    assert to_openapi(schema) == {"type": "array", "maxItems": 3, "items": {}}
    with pytest.raises(SchemaError, match=r"prefixItems and its tail on OpenAPI 3\.0"):
        to_openapi(schema, strict=True)


def test_prefix_items_beside_a_positional_items_list_is_refused() -> None:
    """The draft 4 positional items list stays refused beside prefixItems too."""
    with pytest.raises(SchemaError, match="positional list"):
        from_json_schema({"prefixItems": [{}], "items": [{}]})


@pytest.mark.parametrize(
    "validator",
    [Unique(), Contains(1), MultipleOf(2), Range(min=1), Length(min=2)],
)
def test_typeless_constraint_round_trips(validator: object) -> None:
    """A typeless constraint encodes and decodes back into an enforcing validator."""
    schema = from_json_schema(to_json_schema(Schema(validator)))
    # Each must still reject a value that violates the constraint after the trip.
    bad = {
        "Unique": [1, 1],
        "Contains": [2, 3],
        "MultipleOf": 3,
        "Range": 0,
        "Length": "",
    }[type(validator).__name__]
    with pytest.raises(Invalid):
        schema(bad)


def test_typeless_multiple_constraints_combine() -> None:
    """A typeless schema with several constraints enforces all of them."""
    schema = from_json_schema({"minimum": 1, "multipleOf": 2})
    assert schema(4) == 4
    with pytest.raises(Invalid):
        schema(3)  # not a multiple of 2
    with pytest.raises(Invalid):
        schema(0)  # below the minimum


def test_typeless_pattern_constrains_strings() -> None:
    """A typeless schema with only a pattern still enforces the pattern."""
    schema = from_json_schema({"pattern": "^a+$"})
    assert schema("aaa") == "aaa"
    with pytest.raises(Invalid):
        schema("bbb")


def test_base64_round_trips_via_content_encoding() -> None:
    """Base64 encodes to contentEncoding and decodes back into an enforcing Base64."""
    schema = from_json_schema(to_json_schema(Schema(Base64())))
    assert schema("aGVsbG8=") == "aGVsbG8="
    with pytest.raises(Invalid):
        schema("!!! not base64 @@@")


def test_boolean_schema_true_accepts_anything() -> None:
    """A ``true`` schema accepts any value."""
    assert from_json_schema(True)({"any": "thing"}) == {"any": "thing"}


def test_boolean_schema_false_rejects_everything() -> None:
    """A ``false`` schema rejects every value."""
    with pytest.raises(Invalid):
        from_json_schema(False)(1)


def test_forbidden_property_round_trips() -> None:
    """A Forbidden key encodes to a ``false`` property and decodes back to Forbidden."""
    schema = from_json_schema(
        to_json_schema(Schema({Forbidden("x"): object, "y": int})),
    )
    assert schema({"y": 1}) == {"y": 1}
    with pytest.raises(Invalid):
        schema({"x": 1, "y": 1})


def test_positional_items_list_is_a_clean_schema_error() -> None:
    """The Draft-4 positional ``items`` list form is refused with a clean SchemaError."""
    with pytest.raises(SchemaError, match="prefixItems"):
        from_json_schema({"type": "array", "items": [{"type": "integer"}]})


def test_non_integer_item_count_is_a_clean_schema_error() -> None:
    """A non-integer minItems/maxItems is refused at decode, not leaked at validation."""
    with pytest.raises(SchemaError, match="minItems"):
        from_json_schema({"type": "array", "minItems": "3"})


@pytest.mark.parametrize("keyword", ["anyOf", "allOf", "enum"])
def test_non_array_combinator_is_a_clean_schema_error(keyword: str) -> None:
    """A non-array anyOf/allOf/enum is refused with a clean SchemaError."""
    with pytest.raises(SchemaError, match=keyword):
        from_json_schema({keyword: {"not": "an array"}})


def test_const_non_scalar_is_an_equality_check() -> None:
    """A const list or dict matches only that exact value, not a sub-schema."""
    list_schema = from_json_schema({"const": [1, 2]})
    assert list_schema([1, 2]) == [1, 2]
    for bad in ([2, 1], [1], []):
        with pytest.raises(Invalid):
            list_schema(bad)

    dict_schema = from_json_schema({"const": {"a": 1}})
    assert dict_schema({"a": 1}) == {"a": 1}
    with pytest.raises(Invalid):
        dict_schema({})


def test_one_of_decodes_with_exact_one_semantics() -> None:
    """oneOf accepts a value matching exactly one branch, not zero and not several."""
    schema = from_json_schema({"oneOf": [{"type": "integer"}, {"type": "string"}]})
    assert schema(1) == 1
    assert schema("a") == "a"
    with pytest.raises(Invalid):
        schema(1.5)  # matches neither branch


def test_one_of_rejects_a_value_matching_multiple_branches() -> None:
    """A value matching two oneOf branches is rejected, where anyOf would accept it."""
    schema = from_json_schema(
        {"oneOf": [{"type": "number", "minimum": 0}, {"type": "number", "maximum": 10}]}
    )
    assert schema(-1) == -1  # only the maximum branch
    assert schema(11) == 11  # only the minimum branch
    with pytest.raises(Invalid):
        schema(5)  # matches both branches


def test_one_of_must_be_an_array() -> None:
    """A non-array oneOf is a schema definition error."""
    from probatio import SchemaError  # noqa: PLC0415

    with pytest.raises(SchemaError, match="oneOf"):
        from_json_schema({"oneOf": {"type": "integer"}})


def test_unevaluated_keywords_fail_closed() -> None:
    """unevaluatedProperties/Items are restrictive and unhandled, so refused."""
    from probatio import SchemaError  # noqa: PLC0415

    for keyword in ("unevaluatedProperties", "unevaluatedItems"):
        with pytest.raises(SchemaError, match="not supported"):
            from_json_schema({"type": "object", keyword: False})


def test_not_decodes_to_a_negation() -> None:
    """not accepts a value only when the inner schema rejects it."""
    schema = from_json_schema({"not": {"type": "string"}})
    assert schema(1) == 1
    with pytest.raises(Invalid):
        schema("x")


def test_format_byte_decodes_to_base64() -> None:
    """The OpenAPI 'byte' format maps to Base64, like contentEncoding base64."""
    schema = from_json_schema({"type": "string", "format": "byte"})
    assert schema("aGVsbG8=") == "aGVsbG8="
    with pytest.raises(Invalid):
        schema("!!! not base64 !!!")


@pytest.mark.parametrize(
    "node",
    [
        {"patternProperties": {"^x": {"type": "integer"}}},
        {"dependentSchemas": {"a": {"type": "object"}}},
        {"if": {"type": "string"}, "then": {"minLength": 1}},
    ],
)
def test_unsupported_keyword_fails_closed(node: dict[str, object]) -> None:
    """A restrictive keyword probatio cannot honor is refused, not silently dropped."""
    with pytest.raises(SchemaError, match="not supported"):
        from_json_schema(node)


def test_symmetric_dependent_required_decodes_to_an_inclusive_group() -> None:
    """A symmetric all-or-none dependentRequired becomes an Inclusive group."""
    from probatio.markers import Inclusive  # noqa: PLC0415

    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"lat": {"type": "number"}, "lon": {"type": "number"}},
            "dependentRequired": {"lat": ["lon"], "lon": ["lat"]},
        },
    )
    assert [
        type(key).__name__ for key in schema.schema if isinstance(key, Inclusive)
    ] == [
        "Inclusive",
        "Inclusive",
    ]
    assert schema({"lat": 1.0, "lon": 2.0}) == {"lat": 1.0, "lon": 2.0}
    assert schema({}) == {}
    with pytest.raises(Invalid):
        schema({"lat": 1.0})


def test_dependent_required_round_trips_an_inclusive_group() -> None:
    """to_json_schema then from_json_schema preserves an Inclusive group's behavior."""
    from probatio.markers import Inclusive  # noqa: PLC0415

    original = Schema(
        {Inclusive("a", "grp"): int, Inclusive("b", "grp"): int},
    )
    rebuilt = from_json_schema(to_json_schema(original))
    assert rebuilt({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    assert rebuilt({}) == {}
    with pytest.raises(Invalid):
        rebuilt({"a": 1})


def test_three_member_dependent_required_group_is_all_or_none() -> None:
    """A three-way symmetric dependentRequired becomes one all-or-none group."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {name: {} for name in ("a", "b", "c")},
            "dependentRequired": {
                "a": ["b", "c"],
                "b": ["a", "c"],
                "c": ["a", "b"],
            },
        },
    )
    assert schema({"a": 1, "b": 2, "c": 3}) == {"a": 1, "b": 2, "c": 3}
    assert schema({}) == {}
    with pytest.raises(Invalid):
        schema({"a": 1, "b": 2})


def test_underscored_property_names_do_not_merge_distinct_groups() -> None:
    """Group ids stay distinct even when member names contain the separator.

    Joining member names would alias ``{a_b, c}`` and ``{a, b_c}`` (both read
    ``a_b_c``) and merge two unrelated all-or-none groups. Each group must stay
    independent: satisfying one leaves the other free.
    """
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {name: {} for name in ("a_b", "c", "a", "b_c")},
            "dependentRequired": {
                "a_b": ["c"],
                "c": ["a_b"],
                "a": ["b_c"],
                "b_c": ["a"],
            },
        },
    )
    # The first group is satisfied and the second is empty: valid only if the two
    # groups did not merge into one four-way all-or-none.
    assert schema({"a_b": 1, "c": 2}) == {"a_b": 1, "c": 2}
    with pytest.raises(Invalid):
        schema({"a_b": 1})


def test_vacuous_dependent_required_adds_no_group() -> None:
    """A member depending on nothing is a no-op: it adds no Inclusive constraint."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "dependentRequired": {"a": []},
        },
    )
    assert schema({}) == {}
    assert schema({"a": 1}) == {"a": 1}


@pytest.mark.parametrize(
    "dependent",
    [
        {"a": ["a"]},  # a self-dependency is not a group
        ["a", "b"],  # not an object
        {1: ["a"]},  # a non-string key
        {"a": "b"},  # a dependency list that is not a list
        {"a": [1]},  # a dependency that is not a property name
    ],
)
def test_malformed_dependent_required_is_refused(dependent: object) -> None:
    """A dependentRequired the keyword does not allow is refused."""
    node = {
        "type": "object",
        "properties": {name: {} for name in ("a", "b", "c")},
        "dependentRequired": dependent,
    }
    with pytest.raises(SchemaError):
        from_json_schema(node)


def test_dependent_required_naming_an_undeclared_property_is_a_rule() -> None:
    """A group with an undeclared member cannot be Inclusive, so each entry is a rule."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {}},
            "dependentRequired": {"a": ["b"], "b": ["a"]},
        },
    )

    assert schema({}) == {}
    with pytest.raises(Invalid):
        schema({"a": 1})


def test_asymmetric_dependent_required_decodes_to_required_with() -> None:
    """One name requiring others, and not the reverse, is a RequiredWith rule."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"tls": {}, "cert": {}, "key": {}},
            "dependentRequired": {"tls": ["cert", "key"]},
        },
    )

    assert schema({}) == {}
    assert schema({"cert": 1}) == {"cert": 1}
    assert schema({"tls": 1, "cert": 2, "key": 3}) == {"tls": 1, "cert": 2, "key": 3}
    with pytest.raises(Invalid):
        schema({"tls": 1, "cert": 2})


@pytest.mark.parametrize(
    ("dependent", "required"),
    [
        ({"a": ["b"]}, []),
        ({"a": ["b"], "b": ["a"], "c": ["a"]}, []),
        ({"a": ["b", "b"], "c": []}, []),
        ({"a": ["b"], "b": ["a"], "c": ["d"], "d": ["c"]}, []),
        ({"a": ["b"], "b": ["c"]}, []),
        ({"b": ["a"], "c": ["a"], "a": ["b"]}, []),
        ({"a": ["b"], "b": ["a"]}, ["a"]),
    ],
)
def test_dependent_required_agrees_with_the_reference(
    dependent: dict[str, list[str]], required: list[str]
) -> None:
    """Every dependentRequired shape accepts exactly what the reference accepts."""
    names = "abcd"
    document = {
        "type": "object",
        "properties": {name: {} for name in names},
        "required": required,
        "dependentRequired": dependent,
    }
    # Every subset of the four names, each present with a value.
    instances = [
        {name: 1 for index, name in enumerate(names) if mask & (1 << index)}
        for mask in range(16)
    ]

    _agrees_with_reference(document, instances)


def test_a_dependent_required_rule_is_not_met_by_a_default() -> None:
    """A default fills the output, but the rule judges the instance as it came in."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"tls": {}, "cert": {"type": "string", "default": "x"}},
            "dependentRequired": {"tls": ["cert"]},
        },
    )

    assert schema({}) == {"cert": "x"}
    with pytest.raises(Invalid):
        schema({"tls": True})


def test_required_with_round_trips_as_dependent_required() -> None:
    """A RequiredWith goes out as dependentRequired and comes back the same rule."""
    original = Schema(
        All({"tls": bool, "cert": str, "key": str}, RequiredWith("tls", "cert", "key")),
    )
    instances = [{}, {"tls": True}, {"tls": True, "cert": "c"}, {"cert": "c"}]
    instances.append({"tls": True, "cert": "c", "key": "k"})

    for encode, decode in (
        (to_json_schema, from_json_schema),
        (partial(to_openapi, openapi_version="3.1.0"), from_openapi),
    ):
        written = encode(original, strict=True)
        rebuilt = decode(written)

        assert written["dependentRequired"] == {"tls": ["cert", "key"]}
        assert encode(rebuilt, strict=True) == written
        for instance in instances:
            assert _accepts(rebuilt, instance) == _accepts(original, instance)


def test_mixed_dependent_required_keeps_its_inclusive_group() -> None:
    """An all-or-none group stays Inclusive beside a one-way rule."""
    from probatio.markers import Inclusive  # noqa: PLC0415

    schema = from_json_schema(
        {
            "type": "object",
            "properties": {name: {} for name in "abcd"},
            "dependentRequired": {"a": ["b"], "b": ["a"], "c": ["d"]},
        },
    )

    assert isinstance(schema.schema, All)
    mapping = schema.schema.validators[-1].schema
    assert sorted(key.schema for key in mapping if isinstance(key, Inclusive)) == [
        "a",
        "b",
    ]


def test_exclusive_and_inclusive_bounds_keep_the_tighter_one() -> None:
    """When minimum and exclusiveMinimum are both present, the tighter bound wins."""
    schema = from_json_schema(
        {"type": "integer", "minimum": 1, "exclusiveMinimum": 5},
    )
    assert schema(6) == 6
    for bad in (3, 5, 1):
        with pytest.raises(Invalid):
            schema(bad)


def test_draft4_exclusive_minimum_boolean() -> None:
    """The Draft-04 boolean exclusiveMinimum flips minimum to exclusive."""
    schema = from_json_schema(
        {"type": "integer", "minimum": 5, "exclusiveMinimum": True},
    )
    assert schema(6) == 6
    with pytest.raises(Invalid):
        schema(5)


def test_bare_object_accepts_any_object() -> None:
    """{"type": "object"} with no properties accepts any object, not only an empty one."""
    schema = from_json_schema({"type": "object"})
    assert schema({"a": 1}) == {"a": 1}
    assert schema({}) == {}
    with pytest.raises(Invalid):
        schema([1])


def test_explicit_closed_empty_object() -> None:
    """additionalProperties:false with no properties stays a closed (empty-only) object."""
    schema = from_json_schema({"type": "object", "additionalProperties": False})
    assert schema({}) == {}
    with pytest.raises(Invalid):
        schema({"a": 1})


def test_min_and_max_properties() -> None:
    """minProperties/maxProperties bound the number of keys."""
    schema = from_json_schema(
        {
            "type": "object",
            "minProperties": 1,
            "maxProperties": 2,
            "additionalProperties": True,
        },
    )

    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(Invalid):
        schema({})
    with pytest.raises(Invalid):
        schema({"a": 1, "b": 2, "c": 3})


def test_contains_under_array_type() -> None:
    """contains is honored under an explicit array type, not only typeless."""
    schema = from_json_schema({"type": "array", "contains": {"const": 5}})
    assert schema([1, 5, 2]) == [1, 5, 2]
    with pytest.raises(Invalid):
        schema([1, 2])


def test_min_and_max_contains() -> None:
    """minContains/maxContains bound how many items must match contains."""
    schema = from_json_schema(
        {"type": "array", "contains": {"const": 5}, "minContains": 2, "maxContains": 3},
    )

    assert schema([5, 5]) == [5, 5]
    assert schema([5, 5, 5, 1]) == [5, 5, 5, 1]
    with pytest.raises(Invalid):
        schema([5, 1])  # only one match, below minContains
    with pytest.raises(Invalid):
        schema([5, 5, 5, 5])  # four matches, above maxContains


def test_contains_count_on_a_non_collection() -> None:
    """A counted contains passes a non-array vacuously, and never leaks a TypeError.

    ``contains`` constrains arrays; the spec has every other type satisfy it
    without inspection, which the reference implementation agrees with.
    """
    schema = from_json_schema({"contains": {"const": 5}, "minContains": 1})
    assert schema(5) == 5
    assert schema([5]) == [5]
    with pytest.raises(Invalid):
        schema([1, 2])


def test_max_and_exclusive_maximum_keep_the_tighter_one() -> None:
    """When maximum and exclusiveMaximum are both present, the tighter bound wins."""
    schema = from_json_schema(
        {"type": "integer", "maximum": 10, "exclusiveMaximum": 5},
    )
    assert schema(4) == 4
    for bad in (5, 6, 10):
        with pytest.raises(Invalid):
            schema(bad)


def test_not_and_contains_count_repr_readably() -> None:
    """The internal not/contains-count validators repr readably for error paths."""
    not_schema = from_json_schema({"not": {"type": "string"}})
    assert "Not(" in repr(not_schema.schema)
    count_schema = from_json_schema({"contains": {"const": 5}, "minContains": 2})
    assert "ContainsCount(" in repr(count_schema.schema)
    typeless_schema = from_json_schema({"required": ["a"]})
    assert "WhenType(dict" in repr(typeless_schema.schema)


@pytest.mark.parametrize(
    "node",
    [
        {"type": {"a": 1}},  # an unhashable type value
        {"type": 5},  # a non-string, non-array type
        {"$ref": 269},  # a non-string $ref
        {"type": "integer", "minimum": {"a": 1}},  # a non-numeric bound
        {"type": "integer", "minimum": 1, "exclusiveMinimum": {"a": 1}},
        {"multipleOf": {"a": 1}},  # a non-numeric multipleOf
        {"type": "string", "minLength": {"a": 1}},  # a non-integer length bound
        {"pattern": "?]["},  # not a valid regular expression
    ],
)
def test_malformed_keyword_values_fail_closed(node: dict[str, object]) -> None:
    """A keyword carrying a wrong-typed or malformed value is refused, not leaked.

    These cases were found by the fuzz harness: each previously leaked a raw
    TypeError, AttributeError, or re.error out of the untrusted decode path.
    """
    with pytest.raises(SchemaError):
        from_json_schema(node)


def test_non_string_format_is_ignored_not_a_leak() -> None:
    """A malformed (non-string) ``format`` is treated as absent, not a TypeError.

    ``_FROM_FORMATS.get(<dict>)`` would raise ``unhashable type``; the decoder
    treats the bad hint as no format and still decodes a plain string. Found by the
    atheris fuzz harness.
    """
    schema = from_json_schema({"type": "string", "format": {}})
    assert schema("hello") == "hello"


def test_structurally_malformed_schema_fails_closed() -> None:
    """A malformed untrusted schema raises SchemaError, never a leaked TypeError.

    Exhaustively type-checking every field is impractical, so the decoder fails
    closed: a structural mismatch a specific check did not catch (a bool where an
    array is expected) becomes a clean SchemaError. Found by the atheris fuzz
    harness.
    """
    with pytest.raises(SchemaError, match="malformed"):
        from_json_schema({"type": "array", "items": {"anyOf": True}})


def test_plain_contains_matches_a_subschema_not_membership() -> None:
    """Plain ``contains`` requires an element matching the subschema, not equality.

    JSON Schema ``contains`` is satisfied when at least one element validates
    against the subschema, so ``{"contains": {"type": "integer"}}`` accepts a list
    that holds any integer. Decoding it to probatio's ``Contains`` (a literal
    membership test) would wrongly reject such a list.
    """
    schema = from_json_schema({"contains": {"type": "integer"}})
    assert schema(["a", 1]) == ["a", 1]
    with pytest.raises(Invalid):
        schema(["a", "b"])


def test_allof_keeps_a_sibling_constraint() -> None:
    """A keyword beside ``allOf`` is enforced too, not dropped (fail closed)."""
    schema = from_json_schema({"allOf": [{"type": "integer"}], "minimum": 5})
    assert schema(7) == 7
    with pytest.raises(Invalid):
        schema(3)  # below the sibling minimum


def test_not_keeps_a_sibling_constraint() -> None:
    """A keyword beside ``not`` is enforced too, not dropped (fail closed)."""
    schema = from_json_schema({"not": {"type": "string"}, "minimum": 5})
    assert schema(7) == 7
    with pytest.raises(Invalid):
        schema(3)  # below the sibling minimum


def test_anyof_keeps_a_sibling_type() -> None:
    """A ``type`` beside ``anyOf`` is enforced too, not dropped (fail closed)."""
    schema = from_json_schema(
        {"anyOf": [{"minimum": 0}, {"minimum": 100}], "type": "integer"},
    )
    assert schema(5) == 5
    with pytest.raises(Invalid):
        schema("5")  # the sibling type rejects a string


def test_unique_items_under_array_type() -> None:
    """uniqueItems is honored under an explicit array type, not only typeless."""
    schema = from_json_schema({"type": "array", "uniqueItems": True})
    assert schema([1, 2]) == [1, 2]
    with pytest.raises(Invalid):
        schema([1, 1])


def test_unique_array_round_trips_through_the_codec() -> None:
    """All([int], Unique()) survives encode then decode and still rejects duplicates."""
    schema = from_json_schema(to_json_schema(Schema(All([int], Unique()))))
    assert schema([1, 2]) == [1, 2]
    with pytest.raises(Invalid):
        schema([1, 1])


def test_array_length_round_trips_as_item_count() -> None:
    """An array length encodes as minItems/maxItems and decodes back enforcing it."""
    schema = from_json_schema(to_json_schema(Schema(All([int], Length(min=2)))))
    assert schema([1, 2]) == [1, 2]
    with pytest.raises(Invalid):
        schema([1])  # below the array length


def test_unrecognized_type_is_rejected() -> None:
    """An unknown ``type`` name fails closed rather than accepting anything."""
    with pytest.raises(SchemaError, match="not a recognized type name"):
        from_json_schema({"type": "nonsense"})


def test_unrecognized_type_is_rejected_even_with_a_constraint() -> None:
    """A sibling constraint does not rescue an unknown ``type``; it still fails closed."""
    with pytest.raises(SchemaError, match="not a recognized type name"):
        from_json_schema({"type": "nonsense", "minimum": 5})


def test_unrecognized_type_in_a_type_array_is_rejected() -> None:
    """An unknown name inside a ``type`` array fails closed too (issue: fail-open widen)."""
    with pytest.raises(SchemaError, match="not a recognized type name"):
        from_json_schema({"type": ["integer", "nonsense"]})


def test_object_length_round_trips_as_property_count() -> None:
    """An object length encodes as min/maxProperties and decodes back enforcing it."""
    source = {"type": "object", "additionalProperties": True, "minProperties": 2}
    schema = from_json_schema(to_json_schema(from_json_schema(source)))
    assert schema({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    with pytest.raises(Invalid):
        schema({"a": 1})  # below the property count


def test_typeless_object_assertions_are_honored() -> None:
    """properties/required without a type still constrain objects (fail closed)."""
    schema = from_json_schema(
        {"properties": {"a": {"type": "integer"}}, "required": ["a"]},
    )
    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid):
        schema({})
    with pytest.raises(MultipleInvalid):
        schema({"a": "text"})


def test_typeless_object_assertions_pass_other_types() -> None:
    """Object keywords without a type apply only to objects; other values pass."""
    schema = from_json_schema({"required": ["a"]})
    assert schema("not an object") == "not an object"
    assert schema(42) == 42


def test_typeless_array_assertions_are_honored() -> None:
    """items/minItems without a type still constrain arrays (fail closed)."""
    schema = from_json_schema({"items": {"type": "integer"}, "minItems": 2})
    assert schema([1, 2]) == [1, 2]
    with pytest.raises(MultipleInvalid):
        schema(["x", "y"])
    with pytest.raises(MultipleInvalid):
        schema([1])


def test_typeless_array_assertions_pass_other_types() -> None:
    """Array keywords without a type apply only to arrays; other values pass."""
    schema = from_json_schema({"minItems": 2})
    assert schema("ab") == "ab"
    assert schema({"a": 1}) == {"a": 1}


def test_required_without_properties_enforces_presence() -> None:
    """A required name with no properties entry still requires the key."""
    schema = from_json_schema({"type": "object", "required": ["a"]})
    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid):
        schema({})


def test_required_without_properties_keeps_extras_open() -> None:
    """Bare required declares no property set, so undeclared keys stay allowed."""
    schema = from_json_schema({"type": "object", "required": ["a"]})
    assert schema({"a": 1, "b": 2}) == {"a": 1, "b": 2}


def test_required_key_honors_additional_properties_schema() -> None:
    """An undeclared required key is an additional property, so its schema applies."""
    schema = from_json_schema(
        {
            "type": "object",
            "required": ["a"],
            "additionalProperties": {"type": "integer"},
        },
    )
    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid):
        schema({"a": "text"})


def test_items_anyof_sibling_keywords_apply() -> None:
    """A keyword beside anyOf inside items is enforced, not silently dropped."""
    schema = from_json_schema(
        {
            "type": "array",
            "items": {
                "anyOf": [{"type": "string"}, {"type": "integer"}],
                "not": {"const": "x"},
            },
        },
    )
    assert schema(["y", 1]) == ["y", 1]
    with pytest.raises(MultipleInvalid):
        schema(["x"])


@pytest.mark.parametrize("keyword", ["$dynamicRef", "$recursiveRef"])
def test_dynamic_references_fail_closed(keyword: str) -> None:
    """A dynamic reference is a constraint probatio cannot honor, so it is refused."""
    with pytest.raises(SchemaError, match="not supported"):
        from_json_schema({keyword: "#meta"})


@pytest.mark.parametrize("key", ["exclusiveMinimum", "exclusiveMaximum"])
@pytest.mark.parametrize("flag", [True, False])
def test_draft4_boolean_exclusive_without_partner_is_refused(
    key: str,
    flag: bool,  # noqa: FBT001
) -> None:
    """A Draft-4 boolean exclusive bound without its inclusive partner is malformed."""
    with pytest.raises(SchemaError, match="Draft 4"):
        from_json_schema({"type": "integer", key: flag})


def test_required_property_default_does_not_satisfy_presence() -> None:
    """default is an annotation: it never satisfies required (spec semantics)."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "integer", "default": 5}},
            "required": ["a"],
        },
    )
    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid):
        schema({})


@pytest.mark.parametrize(
    "value",
    [
        "2024-01-01T00:00:00Z",
        "2024-01-01T00:00:00+02:00",
        "2024-01-01T00:00:00.123Z",
        "2024-01-01t00:00:00z",
        "2024-01-01T00:00:00",
    ],
)
def test_format_datetime_accepts_rfc3339(value: str) -> None:
    """format: date-time accepts RFC 3339 forms (Z, offsets, fractions, lowercase)."""
    schema = from_json_schema({"type": "string", "format": "date-time"})
    assert schema(value) == value


@pytest.mark.parametrize(
    "value",
    ["2024-01-01", "not a date", "2024-01-01T99:00:00Z", 20240101],
)
def test_format_datetime_rejects_non_timestamps(value: object) -> None:
    """format: date-time still rejects bare dates, garbage, and non-strings."""
    schema = from_json_schema({"type": "string", "format": "date-time"})
    with pytest.raises(MultipleInvalid):
        schema(value)


@pytest.mark.parametrize(
    "value",
    ["14:30:00", "14:30:00.5", "14:30:00+02:00", "23:20:50Z"],
)
def test_format_time_accepts_rfc3339(value: str) -> None:
    """format: time accepts fractions and UTC offsets per RFC 3339."""
    schema = from_json_schema({"type": "string", "format": "time"})
    assert schema(value) == value


@pytest.mark.parametrize("value", ["14:30", "99:00:00", "nope"])
def test_format_time_rejects_partial_or_garbage(value: str) -> None:
    """format: time requires at least HH:MM:SS and a parsable time."""
    schema = from_json_schema({"type": "string", "format": "time"})
    with pytest.raises(MultipleInvalid):
        schema(value)


def test_format_datetime_and_time_round_trip() -> None:
    """The RFC 3339 validators re-emit their format keyword."""
    for document in (
        {"type": "string", "format": "date-time"},
        {"type": "string", "format": "time"},
    ):
        assert to_json_schema(from_json_schema(document)) == document


def test_integer_follows_the_json_data_model() -> None:
    """type: integer rejects booleans and accepts a float with a zero fraction."""
    schema = from_json_schema({"type": "integer"})
    assert schema(3) == 3
    assert schema(1.0) == 1.0
    with pytest.raises(MultipleInvalid):
        schema(True)
    with pytest.raises(MultipleInvalid):
        schema(1.5)


def test_number_rejects_booleans() -> None:
    """type: number rejects booleans; JSON has no boolean-as-number."""
    schema = from_json_schema({"type": "number"})
    assert schema(1.5) == 1.5
    with pytest.raises(MultipleInvalid):
        schema(True)


def test_enum_keeps_booleans_and_numbers_distinct() -> None:
    """A numeric enum rejects booleans and a boolean enum rejects numbers."""
    numeric = from_json_schema({"enum": [1, 0]})
    assert numeric(1) == 1
    assert numeric(1.0) == 1.0  # numbers compare across int/float per spec
    with pytest.raises(MultipleInvalid):
        numeric(True)
    with pytest.raises(MultipleInvalid):
        numeric(False)

    boolean = from_json_schema({"enum": [True]})
    assert boolean(True) is True
    with pytest.raises(MultipleInvalid):
        boolean(1)


def test_const_keeps_booleans_and_numbers_distinct() -> None:
    """A numeric const rejects the equal-under-Python boolean, and the reverse."""
    one = from_json_schema({"const": 1})
    assert one(1) == 1
    assert one(1.0) == 1.0
    with pytest.raises(MultipleInvalid):
        one(True)

    false = from_json_schema({"const": False})
    assert false(False) is False
    with pytest.raises(MultipleInvalid):
        false(0)


def test_const_container_compares_elementwise_under_json_equality() -> None:
    """A container const keeps nested booleans distinct from nested numbers."""
    schema = from_json_schema({"const": [1, 2]})
    assert schema([1, 2]) == [1, 2]
    assert schema([1.0, 2]) == [1.0, 2]
    with pytest.raises(MultipleInvalid):
        schema([True, 2])

    nested = from_json_schema({"const": {"a": 0}})
    assert nested({"a": 0}) == {"a": 0}
    with pytest.raises(MultipleInvalid):
        nested({"a": False})


def test_const_rejects_a_value_whose_equality_raises() -> None:
    """A hostile __eq__ on the value is a mismatch, never a leaked exception."""

    class Hostile:
        def __eq__(self, other: object) -> bool:
            raise RuntimeError

        __hash__ = None  # type: ignore[assignment]

    schema = from_json_schema({"const": 1})
    with pytest.raises(MultipleInvalid):
        schema(Hostile())


def test_json_strict_enum_const_and_integer_round_trip() -> None:
    """The JSON-strict validators re-emit their keyword through to_json_schema."""
    for document in (
        {"enum": [1, 0]},
        {"const": 1},
        {"type": "integer"},
        {"type": "number"},
    ):
        assert to_json_schema(from_json_schema(document)) == document


def test_unique_items_compares_unhashable_elements_by_value() -> None:
    """uniqueItems accepts distinct arrays/objects and rejects duplicate ones."""
    schema = from_json_schema({"type": "array", "uniqueItems": True})
    assert schema([[1], [2]]) == [[1], [2]]
    assert schema([{"a": 1}, {"a": 2}]) == [{"a": 1}, {"a": 2}]
    with pytest.raises(MultipleInvalid):
        schema([[1], [1]])
    with pytest.raises(MultipleInvalid):
        schema([{"a": 1}, {"a": 1}])


def test_unique_items_follows_json_equality() -> None:
    """uniqueItems keeps 1 distinct from True but not from 1.0 (JSON equality)."""
    schema = from_json_schema({"type": "array", "uniqueItems": True})
    assert schema([1, True]) == [1, True]
    with pytest.raises(MultipleInvalid):
        schema([1, 1.0])


def test_unique_items_rejects_exotic_unhashables_cleanly() -> None:
    """A non-JSON unhashable element is a clean Invalid, not a leaked TypeError."""
    schema = from_json_schema({"type": "array", "uniqueItems": True})
    with pytest.raises(MultipleInvalid):
        schema([{1, 2}, {3}])


def test_unique_items_round_trips() -> None:
    """The JSON uniqueness check re-emits uniqueItems."""
    schema = from_json_schema({"uniqueItems": True})
    assert to_json_schema(schema) == {"uniqueItems": True}


def test_huge_enum_miss_renders_a_capped_message() -> None:
    """An enum miss lists a bounded sample; the structured placeholders stay whole."""
    schema = from_json_schema({"enum": list(range(100_000))})
    with pytest.raises(MultipleInvalid) as caught:
        schema(-1)
    error = caught.value.errors[0]
    assert len(str(caught.value)) < 1_000
    assert "more not shown" in str(caught.value)
    assert len(error.placeholders["values"]) == 100_000


def test_oneof_too_many_matches_has_a_real_message() -> None:
    """A value matching several oneOf branches reports that, not an empty string."""
    schema = from_json_schema({"oneOf": [{"type": "integer"}, {"multipleOf": 2}]})
    with pytest.raises(MultipleInvalid) as caught:
        schema(4)
    assert "matched 2 alternatives, expected at most 1" in str(caught.value)


def test_rfc3339_and_unique_validators_repr_readably() -> None:
    """The internal RFC 3339 and uniqueness validators repr readably."""
    assert "JsonDateTime()" in repr(
        from_json_schema({"type": "string", "format": "date-time"}).schema,
    )
    assert "JsonTime()" in repr(
        from_json_schema({"type": "string", "format": "time"}).schema,
    )
    assert "JsonUnique()" in repr(from_json_schema({"uniqueItems": True}).schema)


def test_unique_items_passes_non_arrays_vacuously() -> None:
    """Typeless uniqueItems constrains arrays only; other values pass (spec)."""
    schema = from_json_schema({"uniqueItems": True})
    assert schema("aa") == "aa"
    assert schema(5) == 5


def test_json_strict_validators_repr_readably() -> None:
    """The internal JSON-strict validators repr readably for error paths."""
    assert "JsonEnum(" in repr(from_json_schema({"enum": [1]}).schema)
    assert "JsonConst(" in repr(from_json_schema({"const": 1}).schema)
    assert "JsonInteger()" in repr(from_json_schema({"type": "integer"}).schema)
    assert "JsonNumber()" in repr(from_json_schema({"type": "number"}).schema)


def test_const_string_container_stays_an_equal_check() -> None:
    """A container const without numbers keeps Equal, not a structural subschema."""
    schema = from_json_schema({"const": ["a", "b"]})
    assert schema(["a", "b"]) == ["a", "b"]
    with pytest.raises(MultipleInvalid):
        schema(["a"])


def test_const_rejects_a_hostile_container_value() -> None:
    """A list subclass whose dunders raise is a mismatch, never a leaked exception."""

    class HostileList(list):
        def __len__(self) -> int:
            raise RuntimeError

    schema = from_json_schema({"const": [1, 2]})
    with pytest.raises(MultipleInvalid):
        schema(HostileList([1, 2]))


def test_type_null_accepts_only_none() -> None:
    """A bare type: null validates only None, not any value (issue: it widened)."""
    schema = from_json_schema({"type": "null"})
    assert schema(None) is None
    for bad in ([], 0, "x", False):
        with pytest.raises(MultipleInvalid):
            schema(bad)


def test_not_round_trips_through_the_encoder() -> None:
    """A decoded 'not' re-encodes to 'not' instead of collapsing to an open schema."""
    once = from_json_schema({"not": {"enum": [0]}})
    assert to_json_schema(once) == {"not": {"enum": [0]}}
    twice = from_json_schema(to_json_schema(once))
    assert twice(5) == 5
    with pytest.raises(MultipleInvalid):
        twice(0)


def test_counted_contains_round_trips_through_the_encoder() -> None:
    """A decoded counted contains re-encodes with its count bounds."""
    once = from_json_schema(
        {"type": "array", "contains": {"const": 9}, "minContains": 2},
    )
    encoded = to_json_schema(once)
    assert encoded["contains"] == {"const": 9}
    assert encoded["minContains"] == 2
    assert "maxContains" not in encoded


def test_plain_contains_round_trips_without_count_keywords() -> None:
    """A plain contains re-encodes without min/maxContains (the spec default)."""
    once = from_json_schema({"type": "array", "contains": {"const": 9}})
    encoded = to_json_schema(once)
    assert "minContains" not in encoded
    assert "maxContains" not in encoded


def test_counted_contains_round_trips_max_bound() -> None:
    """A decoded maxContains bound re-encodes too."""
    once = from_json_schema(
        {"type": "array", "contains": {"const": 9}, "maxContains": 3},
    )
    assert to_json_schema(once)["maxContains"] == 3


def test_ref_resolves_rfc6901_escapes() -> None:
    """A $ref pointer unescapes ~1 to / and ~0 to ~ per RFC 6901."""
    schema = from_json_schema(
        {"$ref": "#/$defs/a~1b", "$defs": {"a/b": {"type": "integer"}}},
    )
    assert schema(5) == 5
    with pytest.raises(MultipleInvalid):
        schema("x")


@pytest.mark.parametrize(
    ("name", "ref"),
    [
        ("a b", "#/$defs/a%20b"),
        ("100%", "#/$defs/100%25"),
        ("a/b", "#/$defs/a~1b"),
        ("a~1b", "#/$defs/a~01b"),
        ("naïve", "#/$defs/na%C3%AFve"),
    ],
)
def test_ref_is_percent_decoded_before_it_is_unescaped(name: str, ref: str) -> None:
    """A $ref is a URI, so its fragment is percent-decoded, then read as a pointer."""
    document = {"$ref": ref, "$defs": {name: {"type": "integer"}}}

    _agrees_with_reference(document, [5, "x", None])


def test_a_percent_encoded_slash_separates_segments() -> None:
    """The pointer is read after percent-decoding, so %2F is a separator."""
    document = {
        "$ref": "#/$defs%2Fa",
        "$defs": {"a": {"type": "integer"}, "$defs/a": {"type": "string"}},
    }

    _agrees_with_reference(document, [5, "x"])


@pytest.mark.parametrize(
    "document",
    [
        {"$defs": {"a b": {"type": "integer"}}, "$ref": "#/$defs/a%20b"},
        {
            "$defs": {"a-b": {"type": "integer"}},
            "type": "object",
            "properties": {"p": {"$ref": "#/$defs/a%2Db"}},
        },
        {
            "$defs": {"node": {"type": "array", "items": {"$ref": "#/$defs/n%6Fde"}}},
            "$ref": "#/$defs/node",
        },
    ],
)
def test_a_percent_encoded_reference_round_trip_settles(
    document: dict[str, Any],
) -> None:
    """Written back out, a percent-encoded reference neither narrows nor drifts."""
    schema = from_json_schema(document)
    written = to_json_schema(schema, strict=True)
    instances = [5, "x", None, {"p": 1}, {"p": "x"}, [], [[]], [1]]

    assert to_json_schema(from_json_schema(written), strict=True) == written
    validator = jsonschema.Draft202012Validator(written)
    for instance in instances:
        assert validator.is_valid(instance) == _accepts(schema, instance)


def test_a_percent_encoded_definition_name_is_kept_as_decoded() -> None:
    """The kept definition name is the one the pointer resolves to."""
    written = to_json_schema(
        from_json_schema(
            {
                "$defs": {"a-b": {"type": "integer"}},
                "type": "object",
                "properties": {"p": {"$ref": "#/$defs/a%2Db"}},
            },
        ),
    )

    assert written["properties"]["p"] == {"$ref": "#/$defs/a-b"}
    assert written["$defs"] == {"a-b": {"type": "integer"}}


def test_ref_resolves_a_plain_name_anchor() -> None:
    """A plain-name fragment refers to the subschema declaring that $anchor."""
    document = {
        "$defs": {"a": {"$anchor": "x", "type": "integer"}},
        "$ref": "#x",
    }

    _agrees_with_reference(document, [5, "x", None])


def test_two_anchors_resolve_in_one_document() -> None:
    """Each plain-name reference finds its own anchor."""
    document = {
        "$defs": {
            "a": {"$anchor": "int", "type": "integer"},
            "b": {"$anchor": "str", "type": "string"},
        },
        "type": "object",
        "properties": {"i": {"$ref": "#int"}, "s": {"$ref": "#str"}},
    }

    _agrees_with_reference(document, [{"i": 1, "s": "x"}, {"i": "x"}, {"s": 1}])


def test_an_anchor_can_close_a_recursive_loop() -> None:
    """A reference by anchor to an enclosing schema ties the knot like a pointer."""
    document = {
        "$anchor": "node",
        "type": "object",
        "properties": {"next": {"$ref": "#node"}, "v": {"type": "integer"}},
    }

    _agrees_with_reference(
        document,
        [{}, {"v": 1}, {"next": {"next": {"v": 2}}}, {"next": {"v": "x"}}, 1],
    )


def test_an_anchor_under_the_root_id_resolves() -> None:
    """The root's $id names the document, so an anchor in it still resolves."""
    document = {
        "$id": "https://example.com/root.json",
        "$defs": {"a": {"items": {"$anchor": "x", "type": "string"}}},
        "$ref": "#x",
    }

    _agrees_with_reference(document, [5, "x"])


def test_a_dynamic_anchor_is_a_plain_name_for_a_ref() -> None:
    """A plain $ref may name a $dynamicAnchor, which declares the name too."""
    document = {
        "type": "array",
        "items": {"$ref": "#items"},
        "$defs": {
            "foo": {"$dynamicAnchor": "items", "$anchor": "items", "type": "string"},
        },
    }

    _agrees_with_reference(document, [["a"], [1], []])


def test_an_anchor_in_data_declares_nothing() -> None:
    """A const, enum, default or example holding $anchor is data, not a schema."""
    document = {
        "$defs": {
            "a": {"$anchor": "x", "type": "integer"},
            "b": {"const": {"$anchor": "x"}, "default": {"$anchor": "x"}},
        },
        "$ref": "#x",
    }

    _agrees_with_reference(document, [5, "x"])


def test_an_anchor_under_a_property_named_like_a_keyword_resolves() -> None:
    """A property called default or $id is a schema, so its anchor resolves."""
    document = {
        "type": "object",
        "properties": {
            "$id": {"type": "string"},
            "default": {"$anchor": "x", "type": "integer"},
        },
        "additionalProperties": {"$ref": "#x"},
    }

    _agrees_with_reference(document, [{"default": 1, "other": 2}, {"other": "x"}])


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"$defs": {"a": {"type": "integer"}}, "$ref": "#x"}, "names no '\\$anchor'"),
        (
            {
                "$defs": {"a": {"$anchor": "x"}, "b": {"$anchor": "x"}},
                "$ref": "#x",
            },
            "more than once",
        ),
        (
            {
                "$defs": {
                    "a": {
                        "$id": "https://example.com/a.json",
                        "$defs": {"b": {"$anchor": "x", "type": "integer"}},
                    },
                },
                "$ref": "#x",
            },
            "nested '\\$id'",
        ),
        (
            {
                "$defs": {
                    "a": {"$id": "other.json", "$anchor": "x", "type": "integer"},
                },
                "$ref": "#x",
            },
            "nested '\\$id'",
        ),
        (
            {
                "$defs": {"a": {"$id": "#legacy", "items": {"$anchor": "x"}}},
                "$ref": "#x",
            },
            "nested '\\$id'",
        ),
        (
            {
                "$defs": {"a": {"$anchor": "x", "type": "integer"}},
                "x-metadata": {"$anchor": "x"},
                "$ref": "#x",
            },
            "more than once",
        ),
        (
            {
                "$defs": {"a": {"$anchor": "x", "type": "integer"}},
                "type": "object",
                "properties": {"p": {"$id": "child.json", "$ref": "#x"}},
            },
            "from under a nested '\\$id'",
        ),
    ],
)
def test_an_anchor_that_cannot_be_resolved_is_refused(
    document: dict[str, Any], message: str
) -> None:
    """A missing, repeated, or embedded anchor is refused rather than guessed at."""
    with pytest.raises(SchemaError, match=message):
        from_json_schema(document)


def test_an_anchor_under_a_component_named_like_a_keyword_resolves() -> None:
    """An OpenAPI component called default is a schema, so its anchor resolves."""
    document = {
        "components": {
            "schemas": {"default": {"$anchor": "item", "type": "integer"}},
            "parameters": {"p": {"schema": {"$anchor": "other", "type": "string"}}},
        },
        "type": "array",
        "items": {"$ref": "#item"},
    }

    assert from_json_schema(document)([1, 2]) == [1, 2]
    with pytest.raises(Invalid):
        from_json_schema(document)(["x"])


def test_a_shared_reference_under_a_nested_id_is_still_refused() -> None:
    """One $ref dict used inside and outside a nested $id is refused, whichever is walked first."""
    shared = {"$ref": "#x"}
    for properties in (
        {"a": shared, "b": {"$id": "child.json", "items": shared}},
        {"b": {"$id": "child.json", "items": shared}, "a": shared},
    ):
        document = {
            "$defs": {"d": {"$anchor": "x", "type": "integer"}},
            "type": "object",
            "properties": properties,
        }
        with pytest.raises(SchemaError, match="from under a nested"):
            from_json_schema(document)


def test_the_anchor_index_survives_a_cyclic_document() -> None:
    """A Python document that holds itself is walked once per container."""
    document: dict[str, Any] = {"$defs": {"a": {"$anchor": "x", "type": "integer"}}}
    document["$defs"]["loop"] = document
    document["$defs"]["list"] = [document]
    document["$ref"] = "#x"

    assert from_json_schema(document)(5) == 5


def test_draft4_exclusive_minimum_false_keeps_the_inclusive_bound() -> None:
    """Draft-4 exclusiveMinimum: false leaves minimum inclusive."""
    schema = from_json_schema(
        {"type": "integer", "minimum": 5, "exclusiveMinimum": False},
    )
    assert schema(5) == 5
    with pytest.raises(MultipleInvalid):
        schema(4)


def test_min_contains_zero_makes_contains_vacuous() -> None:
    """minContains: 0 satisfies contains with no matching element, even for []."""
    schema = from_json_schema(
        {"type": "array", "contains": {"const": 9}, "minContains": 0},
    )
    assert schema([]) == []
    assert schema([1, 2]) == [1, 2]


def test_property_default_that_violates_its_subschema_is_not_applied() -> None:
    """A default its own subschema rejects is left out, so an absent key stays valid.

    JSON Schema treats default as an annotation: it never makes an instance invalid.
    """
    schema = from_json_schema(
        {"type": "object", "properties": {"a": {"type": "integer", "default": "oops"}}},
    )
    assert schema({}) == {}


def test_property_names_constrains_undeclared_keys() -> None:
    """propertyNames decodes to the mapping's key validator (Pydantic dict[Literal, str])."""
    schema = from_json_schema(
        {
            "type": "object",
            "propertyNames": {"enum": ["energy_sources", "device_consumption"]},
            "additionalProperties": {"type": "string"},
        },
    )
    assert schema({"energy_sources": "abc"}) == {"energy_sources": "abc"}
    with pytest.raises(Invalid):
        schema({"nope": "abc"})


def test_property_names_of_type_string_keeps_the_schema_usable() -> None:
    """A key schema of {"type": "string"} is what Zod emits for a record; it decodes."""
    schema = from_json_schema(
        {
            "type": "object",
            "propertyNames": {"type": "string"},
            "additionalProperties": {"type": "string"},
        },
    )
    assert schema({"anything": "x"}) == {"anything": "x"}
    with pytest.raises(Invalid):
        schema({"anything": 1})


def test_property_names_without_additional_properties_leaves_values_free() -> None:
    """propertyNames alone constrains the keys and lets any value through."""
    schema = from_json_schema({"type": "object", "propertyNames": {"enum": ["a"]}})
    assert schema({"a": object}) == {"a": object}
    with pytest.raises(Invalid):
        schema({"b": 1})


def test_property_names_is_not_bypassed_by_additional_properties_true() -> None:
    """An open object still has to satisfy propertyNames; ALLOW_EXTRA would skip it."""
    schema = from_json_schema(
        {
            "type": "object",
            "propertyNames": {"enum": ["a"]},
            "additionalProperties": True,
        },
    )
    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(Invalid):
        schema({"b": 1})


def test_property_names_forbids_a_declared_property_it_rejects() -> None:
    """propertyNames covers declared names, so a contradicted property can never appear."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "propertyNames": {"enum": ["b"]},
        },
    )
    forbidden = [key for key in schema.schema if isinstance(key, Forbidden)]
    assert len(forbidden) == 1
    with pytest.raises(Invalid):
        schema({"a": "x"})


def test_property_names_applies_without_a_type() -> None:
    """A typeless propertyNames constrains objects and passes other values through."""
    schema = from_json_schema({"propertyNames": {"maxLength": 3}})
    assert schema("not an object") == "not an object"
    assert schema({"abc": 1}) == {"abc": 1}
    with pytest.raises(Invalid):
        schema({"toolong": 1})


def test_property_names_round_trips_through_to_json_schema() -> None:
    """A key validator survives the encode/decode round trip as propertyNames."""
    encoded = to_json_schema(Schema({In(["a", "b"]): str}))
    assert encoded["propertyNames"] == {"enum": ["a", "b"]}

    schema = from_json_schema(encoded)
    assert schema({"a": "x"}) == {"a": "x"}
    with pytest.raises(Invalid):
        schema({"zzz": "x"})


def test_property_names_allows_a_declared_property_it_accepts() -> None:
    """A declared name the key schema accepts stays an ordinary property."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "propertyNames": {"enum": ["a"]},
        },
    )
    assert schema({"a": "x"}) == {"a": "x"}
    assert not [key for key in schema.schema if isinstance(key, Forbidden)]


def test_property_names_rejecting_a_required_name_accepts_nothing() -> None:
    """A required name the key schema forbids leaves the object unsatisfiable.

    The name has to be present and may never be present. Forbidding just that key
    would still accept every object that omits it, which is wider than the
    document allows (see ``test_decoder_oracle``).
    """
    schema = from_json_schema(
        {"type": "object", "required": ["a"], "propertyNames": {"enum": ["b"]}},
    )
    with pytest.raises(Invalid):
        schema({"a": 1})
    with pytest.raises(Invalid):
        schema({"b": 1})
    with pytest.raises(Invalid):
        schema({})


@pytest.mark.parametrize("key_schema", [{}, True])
def test_property_names_that_accepts_anything_is_no_constraint(
    key_schema: object,
) -> None:
    """An accept-anything key schema leaves the object's open shape untouched."""
    schema = from_json_schema({"type": "object", "propertyNames": key_schema})
    assert schema({"anything": 1}) == {"anything": 1}


def test_property_names_that_cannot_be_a_key_is_refused() -> None:
    """A key schema decoding to an unhashable mapping cannot take the key slot."""
    with pytest.raises(SchemaError, match="propertyNames"):
        from_json_schema(
            {
                "type": "object",
                "propertyNames": {
                    "type": "object",
                    "properties": {"a": {"type": "string"}},
                },
            },
        )


def test_property_names_rejects_a_non_string_key() -> None:
    """The key schema runs on the key itself, so a non-string key is caught.

    voluptuous-openapi rendered this as ``{Extra: str}``, which constrains only the
    values, so a non-string key passed. A key validator constrains the key.
    """
    schema = from_json_schema(
        {
            "type": "object",
            "propertyNames": {"type": "string"},
            "additionalProperties": {"type": "string"},
        },
    )
    with pytest.raises(Invalid):
        schema({1: "x"})


def test_zod_record_tool_schema_decodes() -> None:
    """A Zod 4 record argument decodes; refusing it broke real MCP servers.

    Verbatim ``z.toJSONSchema`` output for an object holding
    ``z.record(z.string(), z.string())``. Zod emits ``propertyNames`` for every
    record, so refusing the keyword took down any tool with a record argument.
    """
    schema = from_json_schema(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "filters": {
                    "type": "object",
                    "propertyNames": {"type": "string"},
                    "additionalProperties": {"type": "string"},
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    call = {"query": "climate", "filters": {"publication_year": "2020-2024"}}
    assert schema(call) == call
    with pytest.raises(Invalid):
        schema({"query": "climate", "filters": {"publication_year": 2020}})


def test_pydantic_literal_keyed_dict_tool_schema_enforces_its_keys() -> None:
    """A Pydantic dict[Literal[...], str] argument keeps its key constraint.

    Verbatim ``TypeAdapter(str | dict[Literal[...], str] | None).json_schema()``
    output. The old converter dropped the key set entirely and accepted any key.
    """
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {
                "config_hash": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "additionalProperties": {"type": "string"},
                            "propertyNames": {
                                "enum": ["energy_sources", "device_consumption"],
                            },
                            "type": "object",
                        },
                        {"type": "null"},
                    ],
                },
            },
        },
    )
    ok = {"config_hash": {"energy_sources": "deadbeef"}}
    assert schema(ok) == ok
    assert schema({"config_hash": "deadbeef"}) == {"config_hash": "deadbeef"}
    with pytest.raises(Invalid):
        schema({"config_hash": {"bogus_key": "deadbeef"}})


def test_property_names_const_null_keeps_its_constraint() -> None:
    """A key schema decoding to None is a real constraint: no JSON key is null."""
    schema = from_json_schema(
        {
            "type": "object",
            "propertyNames": {"const": None},
            "additionalProperties": {"type": "string"},
        },
    )
    with pytest.raises(Invalid):
        schema({"anything": "x"})


def test_required_undeclared_name_with_no_additional_properties_accepts_nothing() -> (
    None
):
    """additionalProperties false forbids the undeclared name that required demands."""
    schema = from_json_schema(
        {"type": "object", "additionalProperties": False, "required": ["a"]},
    )
    with pytest.raises(Invalid):
        schema({"a": 1})
    with pytest.raises(Invalid):
        schema({})


def test_property_names_const_does_not_replace_a_declared_property() -> None:
    """A literal key schema stays a key validator, not a key equal to a marker."""
    schema = from_json_schema(
        {
            "type": "object",
            "propertyNames": {"const": "a"},
            "properties": {"a": {"type": "integer"}},
            "additionalProperties": {"type": "string"},
        },
    )
    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(Invalid):
        schema({"a": "x"})
    with pytest.raises(Invalid):
        schema({"zz": "x"})


def test_property_names_referring_to_the_root_is_refused() -> None:
    """A key schema pointing at the schema being built cannot be checked yet."""
    with pytest.raises(SchemaError, match="schema being built"):
        from_json_schema(
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "propertyNames": {"$ref": "#"},
            },
        )


def test_property_names_with_a_resolvable_ref_still_decodes() -> None:
    """A $ref key schema that is not self-recursive resolves and constrains keys."""
    schema = from_json_schema(
        {
            "$defs": {"name": {"enum": ["a", "b"]}},
            "type": "object",
            "propertyNames": {"$ref": "#/$defs/name"},
            "additionalProperties": {"type": "string"},
        },
    )
    assert schema({"a": "x"}) == {"a": "x"}
    with pytest.raises(Invalid):
        schema({"zz": "x"})


def test_pattern_is_an_unanchored_search() -> None:
    """JSON Schema pattern matches anywhere in the string, unlike Match."""
    schema = from_json_schema({"type": "string", "pattern": "x"})
    assert schema("ax") == "ax"
    assert schema("xa") == "xa"
    with pytest.raises(Invalid):
        schema("nope")


def test_anchored_pattern_still_anchors() -> None:
    """A pattern the document anchors itself keeps rejecting a matching suffix."""
    schema = from_json_schema({"type": "string", "pattern": "^x"})
    assert schema("xa") == "xa"
    with pytest.raises(Invalid):
        schema("ax")


def test_negated_pattern_does_not_widen() -> None:
    """The search/match gap inverted under not, accepting what the document forbids."""
    schema = from_json_schema({"not": {"pattern": "x"}})
    assert schema("nope") == "nope"
    with pytest.raises(Invalid):
        schema("ax")


def test_pattern_passes_a_non_string_vacuously() -> None:
    """pattern constrains strings; every other type satisfies it without inspection."""
    schema = from_json_schema({"pattern": "x"})
    assert schema(123) == 123
    assert schema("axb") == "axb"
    with pytest.raises(Invalid):
        schema("nope")


def test_decoded_pattern_repr_names_its_source() -> None:
    """The decoded pattern renders readably for error paths."""
    schema = from_json_schema({"type": "string", "pattern": "x"})
    assert "x" in repr(schema.schema)


def test_pattern_round_trips_unanchored() -> None:
    """Re-emitting a decoded pattern keeps its meaning, so it is not re-anchored."""
    encoded = to_json_schema(from_json_schema({"type": "string", "pattern": "x"}))
    again = from_json_schema(encoded)
    assert again("ax") == "ax"


# What ECMA-262 (no ``u`` flag) matches, one BMP code unit at a time, as node 22
# measured it: ASCII digits and word characters, its own whitespace (with the
# byte order mark, without Python's ``\x1c``-``\x1f`` and ``\x85``), and a ``.``
# that stops at every line terminator.
_ECMA_DIGITS = frozenset(range(0x30, 0x3A))
_ECMA_WORD = _ECMA_DIGITS | set(range(0x41, 0x5B)) | {0x5F} | set(range(0x61, 0x7B))
_ECMA_WHITESPACE = frozenset(
    [
        *range(0x09, 0x0E),
        0x20,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
        0xFEFF,
    ]
)
_BMP = frozenset(range(0x10000))
_ECMA_DOT = _BMP - {0x0A, 0x0D, 0x2028, 0x2029}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(r"\d", _ECMA_DIGITS, id="digit"),
        pytest.param(r"\D", _BMP - _ECMA_DIGITS, id="non_digit"),
        pytest.param(r"\w", _ECMA_WORD, id="word"),
        pytest.param(r"\W", _BMP - _ECMA_WORD, id="non_word"),
        pytest.param(r"\s", _ECMA_WHITESPACE, id="space"),
        pytest.param(r"\S", _BMP - _ECMA_WHITESPACE, id="non_space"),
        pytest.param(r"[^\d]", _BMP - _ECMA_DIGITS, id="negated_digit_class"),
        pytest.param(r"[\D]", _BMP - _ECMA_DIGITS, id="non_digit_class"),
        pytest.param(r"[^\w]", _BMP - _ECMA_WORD, id="negated_word_class"),
        pytest.param(r"[\s]", _ECMA_WHITESPACE, id="space_class"),
        pytest.param(r"[^\s]", _BMP - _ECMA_WHITESPACE, id="negated_space_class"),
        pytest.param(r"[\S]", _BMP - _ECMA_WHITESPACE, id="non_space_class"),
        pytest.param(r"[^\S]", _ECMA_WHITESPACE, id="negated_non_space_class"),
        pytest.param(r"[\s\S]", _BMP, id="anything"),
        pytest.param(r"[^\s\S]", frozenset(), id="nothing"),
        pytest.param(r"[\d\S]", _BMP - _ECMA_WHITESPACE, id="digit_or_non_space"),
        pytest.param(r"[^a\S]", _ECMA_WHITESPACE, id="space_but_not_a"),
        pytest.param(r"[^^\S]", _ECMA_WHITESPACE, id="space_but_not_a_caret"),
        pytest.param(r"[\b]", frozenset({0x08}), id="backspace"),
        pytest.param(r".", _ECMA_DOT, id="dot"),
        pytest.param(r".\b", _ECMA_WORD, id="boundary_after"),
        pytest.param(r".\B", _ECMA_DOT - _ECMA_WORD, id="no_boundary_after"),
    ],
)
def test_a_decoded_pattern_reads_its_escapes_the_ecma_way(
    source: str, expected: frozenset[int]
) -> None:
    """Over every BMP character, a decoded escape matches what ECMA-262 matches."""
    compiled = compile_ecma_pattern(f"^(?:{source})$")

    matched = {point for point in _BMP if compiled.search(chr(point))}

    assert matched == expected


@pytest.mark.parametrize(
    ("pattern", "accepted", "rejected"),
    [
        pytest.param(r"^\d+$", "12", "\N{ARABIC-INDIC DIGIT THREE}", id="digit"),
        pytest.param(r"^\w+$", "a_1", "\N{LATIN SMALL LETTER E WITH ACUTE}", id="word"),
        pytest.param(r"^\s$", "\N{ZERO WIDTH NO-BREAK SPACE}", "\x1c", id="space"),
        pytest.param(r"^a\b", "a\N{ARABIC-INDIC DIGIT THREE}", "a1", id="boundary"),
        pytest.param(r"^a.b$", "a b", "a\rb", id="dot"),
        pytest.param(r"^a$", "a", "a\n", id="dollar"),
    ],
)
def test_a_decoded_pattern_matches_what_every_json_schema_validator_does(
    pattern: str, accepted: str, rejected: str
) -> None:
    r"""A decoded ``\d`` turns ``"٣"`` away, as the ECMA ``pattern`` it came from does."""
    for decode in (from_json_schema, from_openapi):
        schema = decode({"type": "string", "pattern": pattern})

        assert schema(accepted) == accepted
        with pytest.raises(Invalid):
            schema(rejected)


def test_a_decoded_not_pattern_lets_a_unicode_digit_through() -> None:
    r"""ECMA's ``\d`` misses ``"٣"``, so a ``not`` around it accepts ``"٣"``."""
    schema = from_json_schema({"not": {"type": "string", "pattern": r"^\d+$"}})

    assert schema("\N{ARABIC-INDIC DIGIT THREE}") == "\N{ARABIC-INDIC DIGIT THREE}"
    with pytest.raises(Invalid):
        schema("12")


@pytest.mark.parametrize(
    "pattern",
    [
        r"^\d+$",
        r"[\s\S]",
        r"^\D.$",
        r"[^a\S]\b",
        r"^[a-z-\s]+$",
        r"^[a-z-\S]+$",
        r"^[\]]$",
    ],
)
def test_a_decoded_ecma_pattern_goes_back_out_as_written(pattern: str) -> None:
    """The decoder reads ECMA escapes its own way, but encodes the source unchanged."""
    document = {"type": "string", "pattern": pattern}

    assert to_json_schema(from_json_schema(document), strict=True) == document
    assert to_openapi(from_openapi(document), strict=True) == document


def test_a_decoded_python_only_pattern_does_not_go_back_out() -> None:
    """A decoded ``(?i)`` loads, but no ECMA consumer could compile it as written."""
    document = {"type": "string", "pattern": "(?i)a"}

    assert to_json_schema(from_json_schema(document)) == {"type": "string"}
    assert to_openapi(from_openapi(document)) == {"type": "string"}
    with pytest.raises(SchemaError):
        to_json_schema(from_json_schema(document), strict=True)
    with pytest.raises(SchemaError):
        to_openapi(from_openapi(document), strict=True)


@pytest.mark.parametrize("source", ["[]a]", "[^]", "a[]"])
def test_a_class_opening_on_a_bracket_is_found(source: str) -> None:
    """A class that opens on ``]`` is found, wherever it stands."""
    assert _opens_a_class_on_a_bracket(source)


@pytest.mark.parametrize("source", ["[[]]", "[a[]", r"[\]]", r"\[]"])
def test_a_bracket_inside_a_class_is_not_an_opening(source: str) -> None:
    """``[]`` inside a class (a member ``[``, then the close) is not an opening."""
    assert not _opens_a_class_on_a_bracket(source)


def test_a_decoded_octal_escape_keeps_its_length_beside_non_space() -> None:
    r"""``[\0\S11]`` is NUL, non-space, ``1``: never ``\011``, a tab."""
    schema = from_json_schema({"type": "string", "pattern": r"^[\0\S11]$"})

    assert schema("\x00") == "\x00"
    assert schema("1") == "1"
    with pytest.raises(Invalid):
        schema("\t")


def test_a_decoded_unicode_digit_range_beside_non_space_stays_a_range() -> None:
    """A Unicode digit range after ``\\S`` stays a range; a no-break space is not in it."""
    schema = from_json_schema({"type": "string", "pattern": "^[\\S\u0663-\u0665]$"})

    assert schema("\u0664") == "\u0664"
    with pytest.raises(Invalid):
        schema("\xa0")


def test_a_decoded_non_boundary_takes_the_empty_string() -> None:
    r"""ECMA's ``\B`` matches ``""``, which Python's only does from 3.14 on."""
    schema = from_json_schema({"type": "string", "pattern": r"^\B$"})

    assert schema("") == ""
    with pytest.raises(Invalid):
        schema("a")


@pytest.mark.parametrize(
    "pattern",
    [
        pytest.param("(?u)a", id="unicode_flag_beside_ascii"),
        pytest.param("a[bc", id="unterminated_class"),
        pytest.param("[]a]", id="empty_class"),
        pytest.param("[^]", id="any_character_class"),
        pytest.param(r"[\x00-\s]", id="range_ending_on_whitespace"),
        pytest.param(r"[\s-z]", id="range_starting_on_whitespace"),
        pytest.param(r"[\x00-\Sz]", id="range_ending_on_non_whitespace"),
        pytest.param("a)", id="unbalanced_group"),
        pytest.param("a{4294967296}", id="repeat_count_too_large"),
        pytest.param("a{1,4294967296}", id="repeat_bound_too_large"),
        pytest.param("(?<=a{4294967296})b", id="lookbehind_count_too_large"),
    ],
)
def test_a_pattern_python_cannot_read_the_ecma_way_is_refused(pattern: str) -> None:
    """A pattern that does not compile once read the ECMA way is refused."""
    with pytest.raises(SchemaError, match="not a valid regular expression"):
        from_json_schema({"type": "string", "pattern": pattern})


@pytest.mark.parametrize("pattern", [r"^[a\S]+$", r"^[ a\S]+$"])
def test_a_class_with_a_non_space_does_not_backtrack(pattern: str) -> None:
    r"""A decoded ``[a\S]+`` fails fast: its split branches never take one character."""
    schema = from_json_schema({"type": "string", "pattern": pattern})

    # Two branches that both took ``a`` would try 2**40 ways before giving up.
    started = time.perf_counter()
    with pytest.raises(Invalid):
        schema("a" * 40 + "\x00\t")
    assert time.perf_counter() - started < 1


def _agrees_with_reference(document: dict[str, Any], instances: list[Any]) -> None:
    """Assert the decoder and the reference validator accept the same instances."""
    schema = from_json_schema(document)
    reference = jsonschema.Draft202012Validator(document)

    for instance in instances:
        try:
            schema(instance)
            accepted = True
        except Invalid:
            accepted = False

        assert accepted is reference.is_valid(instance), (document, instance)


_ARRAYS: list[Any] = [
    [],
    [1],
    [1, 2],
    [1, 1],
    [1, 2, 3],
    [1, "a"],
    ["a"],
    [5],
    [5, 5],
    [1, 5],
    [1.0, 1],
    [True, 1],
    "a",
    1,
    None,
    {},
]
_CLOSED_PAIR = {
    "prefixItems": [{"type": "integer"}, {"type": "integer"}],
    "items": False,
}


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"minItems": 1},
        {"minItems": 2},
        {"minItems": 3},
        {"maxItems": 0},
        {"maxItems": 1},
        {"maxItems": 2},
        {"maxItems": 5},
        {"minItems": 1, "maxItems": 1},
        {"minItems": 2, "maxItems": 1},
        {"uniqueItems": True},
        {"uniqueItems": False},
        {"contains": {"const": 5}},
        {"contains": {"const": 5}, "minContains": 0},
        {"contains": {"const": 5}, "minContains": 2},
        {"contains": {"const": 5}, "maxContains": 1},
        {"contains": {"type": "integer"}, "minContains": 2, "maxContains": 2},
        {"minItems": 1, "uniqueItems": True, "contains": {"const": 5}},
    ],
)
@pytest.mark.parametrize("typed", [True, False])
def test_closed_prefix_items_matches_the_reference(
    extra: dict[str, Any],
    *,
    typed: bool,
) -> None:
    """A closed prefixItems with any array keyword accepts what the document does."""
    document = {**({"type": "array"} if typed else {}), **_CLOSED_PAIR, **extra}

    _agrees_with_reference(document, _ARRAYS)


@pytest.mark.parametrize(
    "context",
    ["items", "anyOf", "oneOf", "allOf", "not", "properties"],
)
def test_closed_prefix_items_matches_the_reference_when_nested(context: str) -> None:
    """The prefix rule holds under each combinator, in items and in properties."""
    inner = {"type": "array", **_CLOSED_PAIR, "maxItems": 1}
    document: dict[str, Any] = {
        "items": {"items": inner},
        "anyOf": {"anyOf": [inner, {"const": "zzz"}]},
        "oneOf": {"oneOf": [inner, {"const": "zzz"}]},
        "allOf": {"allOf": [inner]},
        "not": {"not": inner},
        "properties": {
            "type": "object",
            "properties": {"p": inner},
            "additionalProperties": True,
        },
    }[context]
    instances = [
        *_ARRAYS,
        "zzz",
        *([value] for value in _ARRAYS),
        *({"p": value} for value in _ARRAYS),
    ]

    _agrees_with_reference(document, instances)


def test_closed_prefix_items_accepts_a_shorter_array() -> None:
    """prefixItems validates the positions present; only minItems makes them mandatory."""
    schema = from_json_schema(
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}, {"type": "string"}],
            "items": False,
        },
    )

    assert schema([]) == []
    assert schema([1]) == [1]
    assert schema([1, "a"]) == [1, "a"]
    with pytest.raises(Invalid):
        schema([1, "a", 2])
    with pytest.raises(Invalid):
        schema(["a"])


def test_closed_prefix_items_reports_the_path_of_a_bad_position() -> None:
    """An element that breaks its position schema is reported at its index."""
    schema = from_json_schema(
        {"type": "array", "prefixItems": [{"type": "integer"}], "items": False},
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema(["a"])

    assert caught.value.errors[0].path == [0]


def test_prefix_items_pinned_to_its_length_is_an_exact_sequence() -> None:
    """minItems and maxItems both equal to the position count keep the ExactSequence."""
    document = {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "items": False,
        "minItems": 2,
        "maxItems": 2,
    }

    schema = from_json_schema(document)

    assert isinstance(schema.schema, ExactSequence)
    with pytest.raises(Invalid):
        schema([1])


def test_exact_sequence_round_trips_through_the_decoder() -> None:
    """to_json_schema then from_json_schema gives an ExactSequence and the same document."""
    document = to_json_schema(Schema(ExactSequence([int, str])))

    decoded = from_json_schema(document)

    assert isinstance(decoded.schema, ExactSequence)
    assert to_json_schema(decoded) == document
    assert decoded([1, "a"]) == [1, "a"]
    for rejected in ([], [1], [1, "a", 2], ["a", 1]):
        with pytest.raises(Invalid):
            decoded(rejected)


def test_empty_prefix_items_only_accepts_the_empty_array() -> None:
    """An empty closed prefix has no position, so only [] is valid."""
    document = {"type": "array", "prefixItems": [], "items": False}

    _agrees_with_reference(document, _ARRAYS)


def test_prefix_items_min_items_beyond_the_positions_accepts_no_array() -> None:
    """minItems above the number of positions can never be met under items: false."""
    document = {**_CLOSED_PAIR, "type": "array", "minItems": 3}

    _agrees_with_reference(document, _ARRAYS)


def test_typeless_prefix_items_passes_a_non_array_through() -> None:
    """Array keywords only apply to arrays, so a value of another type is valid."""
    schema = from_json_schema(_CLOSED_PAIR)

    assert schema("text") == "text"
    assert schema(None) is None
    assert schema([1]) == [1]
    with pytest.raises(Invalid):
        schema([1, 2, 3])


@pytest.mark.parametrize("key", ["minItems", "maxItems"])
def test_prefix_items_refuses_a_malformed_bound(key: str) -> None:
    """A negative bound beside prefixItems is refused like it is on a plain array."""
    with pytest.raises(SchemaError, match=key):
        from_json_schema({**_CLOSED_PAIR, "type": "array", key: -1})


@pytest.mark.parametrize(
    "document",
    [
        {"const": "a", "enum": ["b", "c"]},
        {"const": "a", "enum": ["a", "b"]},
        {"const": "a", "enum": ["a"], "minLength": 2},
        {"const": "a", "enum": ["a"], "type": "string"},
        {"const": "a", "enum": ["a"], "type": "integer"},
        {"const": 1, "enum": [1.0]},
        {"const": 1, "enum": [True]},
        {"const": True, "enum": [1]},
        {"const": True, "enum": [True, False]},
        {"const": 1.0, "enum": [1, 2]},
        {"const": [1], "enum": [[1], [2]]},
        {"const": [1], "enum": [[True]]},
        {"const": None, "enum": [None]},
        {"const": None, "enum": ["a"]},
        {"const": "a"},
        {"enum": ["a", "b"]},
        {"const": 1},
        {"enum": [1, "a"]},
    ],
)
def test_const_and_enum_are_both_honored(document: dict[str, Any]) -> None:
    """A value has to satisfy const and enum together, with JSON-strict equality."""
    instances = [
        "a",
        "b",
        "c",
        "ab",
        1,
        1.0,
        2,
        True,
        False,
        None,
        [1],
        [True],
        [2],
        {},
    ]

    _agrees_with_reference(document, instances)


@pytest.mark.parametrize("context", ["items", "anyOf", "not", "properties"])
def test_const_and_enum_are_both_honored_when_nested(context: str) -> None:
    """The const plus enum conjunction holds under combinators and in properties."""
    inner = {"const": "a", "enum": ["b", "c"]}
    document: dict[str, Any] = {
        "items": {"type": "array", "items": inner},
        "anyOf": {"anyOf": [inner, {"const": "d"}]},
        "not": {"not": inner},
        "properties": {
            "type": "object",
            "properties": {"p": inner},
            "additionalProperties": True,
        },
    }[context]
    instances = ["a", "b", "d", [], ["a"], ["b"], {"p": "a"}, {"p": "b"}, {}]

    _agrees_with_reference(document, instances)


def test_a_property_named_enum_is_not_the_keyword() -> None:
    """Property names that spell keywords stay properties."""
    document = {
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "const": {"type": "string"},
            "enum": {"type": "integer"},
            "prefixItems": {"type": "string"},
        },
    }

    _agrees_with_reference(
        document,
        [
            {},
            {"const": "a"},
            {"const": 1},
            {"enum": 1},
            {"enum": "a"},
            {"prefixItems": "a"},
            {"prefixItems": [1]},
        ],
    )


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "integer", "default": "x"},
        {"type": "integer", "default": None},
        {"type": "integer", "default": 1.5},
        {"type": "string", "default": 1},
        {"type": ["integer", "null"], "default": "x"},
        {"type": "boolean", "default": 1},
        {"type": "array", "minItems": 1, "default": []},
        {"default": 1},
        {"type": "integer", "default": 1},
        {"type": "string", "default": "x"},
        {"type": ["integer", "null"], "default": None},
        {"type": "null", "default": None},
    ],
)
@pytest.mark.parametrize("required", [False, True])
def test_a_default_never_rejects_an_absent_key(
    prop: dict[str, Any],
    *,
    required: bool,
) -> None:
    """default is an annotation, so an absent key is valid exactly when the document says."""
    document: dict[str, Any] = {
        "type": "object",
        "additionalProperties": True,
        "properties": {"n": prop},
        **({"required": ["n"]} if required else {}),
    }
    instances = [{}, {"n": 1}, {"n": "x"}, {"n": None}, {"n": 1.5}, {"n": []}]

    _agrees_with_reference(document, instances)


def test_an_invalid_default_is_not_filled_in() -> None:
    """A default the property rejects is dropped, so it never lands in the output."""
    schema = from_json_schema(
        {"type": "object", "properties": {"n": {"type": "integer", "default": None}}},
    )

    assert schema({}) == {}
    assert schema({"n": 3}) == {"n": 3}
    with pytest.raises(Invalid):
        schema({"n": None})


def test_a_valid_default_is_still_filled_in() -> None:
    """A default the property accepts keeps filling an absent key."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {
                "n": {"type": "integer", "default": 3},
                "tags": {"type": "array", "items": {"type": "string"}, "default": []},
                "m": {"type": ["integer", "null"], "default": None},
            },
        },
    )

    assert schema({}) == {"n": 3, "tags": [], "m": None}
    assert schema({"n": 4}) == {"n": 4, "tags": [], "m": None}


def test_a_default_beside_a_recursive_reference_never_rejects_an_absent_key() -> None:
    """A default that cannot be checked yet is left out rather than risked."""
    document = {
        "type": "object",
        "$defs": {
            "node": {
                "type": "object",
                "properties": {"next": {"$ref": "#/$defs/node", "default": "bad"}},
            },
        },
        "properties": {"root": {"$ref": "#/$defs/node"}},
    }

    schema = from_json_schema(document)

    assert schema({}) == {}
    assert schema({"root": {}}) == {"root": {}}
    assert schema({"root": {"next": {}}}) == {"root": {"next": {}}}


def test_a_default_on_a_property_named_like_a_keyword_is_still_checked() -> None:
    """A property called default or enum carries its own default like any other."""
    schema = from_json_schema(
        {
            "type": "object",
            "properties": {
                "default": {"type": "integer", "default": "x"},
                "enum": {"type": "integer", "default": 2},
            },
        },
    )

    assert schema({}) == {"enum": 2}


def _prefix_document(
    count: int,
    **extra: Any,
) -> dict[str, Any]:
    """Build a closed prefixItems document with ``count`` integer positions."""
    return {
        "type": "array",
        "prefixItems": [{"type": "integer"}] * count,
        "items": False,
        **extra,
    }


def _as_prefix_validator(document: dict[str, Any]) -> _JsonPrefixItems:
    """Decode a document that must come out as the internal prefix validator."""
    node = from_json_schema(document).schema
    assert isinstance(node, _JsonPrefixItems)
    return node


def test_a_long_prefix_decodes_to_one_validator_not_one_per_length() -> None:
    """Decoding stays linear: one validator holds every position, whatever the range."""
    node = _as_prefix_validator(_prefix_document(500))

    assert len(node.validators) == 500
    assert (node.shortest, node.longest) == (0, 500)


@pytest.mark.parametrize("length", [0, 1, 2, 3])
def test_prefix_validator_accepts_every_length_in_its_range(length: int) -> None:
    """Any length from the shortest to the longest is valid, and is returned as is."""
    schema = from_json_schema(_prefix_document(3))
    value = list(range(length))

    assert schema(value) == value


def test_prefix_validator_enforces_its_length_bounds() -> None:
    """A length outside the range raises the same length errors a plain array does."""
    node = _as_prefix_validator(_prefix_document(4, minItems=1, maxItems=3))

    assert node([1]) == [1]
    assert node([1, 2, 3]) == [1, 2, 3]
    with pytest.raises(LengthInvalid) as too_short:
        node([])
    assert too_short.value.translation_key == "length_min"
    with pytest.raises(LengthInvalid) as too_long:
        node([1, 2, 3, 4])
    assert too_long.value.translation_key == "length_max"


def test_prefix_validator_takes_a_list_only() -> None:
    """A non-list, a tuple included, is refused the way a plain array refuses it."""
    node = _as_prefix_validator(_prefix_document(2))

    for rejected in ((1,), "ab", 1, None, {}):
        with pytest.raises(SequenceTypeInvalid) as caught:
            node(rejected)
        assert caught.value.translation_key == "expected_sequence"
    with pytest.raises(Invalid):
        from_json_schema({"type": "array", "items": {"type": "integer"}})((1,))


def test_prefix_validator_reports_every_bad_position_with_its_index() -> None:
    """Each position that fails is reported at its own index, all in one error."""
    schema = from_json_schema(
        {
            "type": "array",
            "prefixItems": [
                {"type": "integer"},
                {"type": "string"},
                {"type": "integer"},
            ],
            "items": False,
        },
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema(["a", 1])

    assert sorted(error.path for error in caught.value.errors) == [[0], [1]]


def test_prefix_validator_renders_readably() -> None:
    """The repr names the range, for error paths."""
    node = _as_prefix_validator(_prefix_document(2))

    assert "shortest=0" in repr(node)
    assert "longest=2" in repr(node)


def test_an_impossible_prefix_range_accepts_no_array() -> None:
    """minItems beyond the positions leaves no valid length, with or without a prefix."""
    for document in (
        _prefix_document(2, minItems=3),
        _prefix_document(2, minItems=2, maxItems=1),
        {"type": "array", "prefixItems": [], "items": False, "minItems": 1},
    ):
        _agrees_with_reference(document, _ARRAYS)
        _as_prefix_validator(document)


def test_prefix_validator_works_in_a_compiled_mapping() -> None:
    """The internal validator runs under compile=True and the default policy."""
    document = {
        "type": "object",
        "additionalProperties": True,
        "properties": {"pair": _prefix_document(2, minItems=1)},
    }

    for compile_flag in (True, None):
        schema = Schema(from_json_schema(document).schema, compile=compile_flag)

        assert schema({"pair": [1]}) == {"pair": [1]}
        assert schema({"pair": [1, 2]}) == {"pair": [1, 2]}
        with pytest.raises(MultipleInvalid) as caught:
            schema({"pair": ["a"]})
        assert caught.value.errors[0].path == ["pair", 0]
        with pytest.raises(MultipleInvalid):
            schema({"pair": []})


@pytest.mark.parametrize(
    "document",
    [
        _prefix_document(2),
        _prefix_document(2, minItems=1),
        _prefix_document(3, maxItems=2),
        _prefix_document(3, minItems=1, maxItems=2),
        _prefix_document(2, minItems=3),
        {"type": "array", "prefixItems": [], "items": False, "minItems": 1},
    ],
)
def test_prefix_validator_re_encodes_to_an_equivalent_document(
    document: dict[str, Any],
) -> None:
    """to_json_schema gives back a document that decodes to the same acceptance."""
    original = from_json_schema(document)
    encoded = to_json_schema(original)

    assert encoded.get("prefixItems") != []
    assert encoded["items"] is False
    _agrees_with_reference(encoded, _ARRAYS)
    again = from_json_schema(encoded)
    for instance in _ARRAYS:
        try:
            original(instance)
            expected = True
        except Invalid:
            expected = False
        try:
            again(instance)
            actual = True
        except Invalid:
            actual = False
        assert actual is expected, (document, instance)


def test_prefix_validator_re_encodes_the_range_keywords() -> None:
    """minItems shows when above zero, maxItems when below the position count."""
    assert to_json_schema(from_json_schema(_prefix_document(3))) == {
        "type": "array",
        "prefixItems": [{"type": "integer"}] * 3,
        "items": False,
    }
    assert to_json_schema(
        from_json_schema(_prefix_document(3, minItems=1, maxItems=2)),
    ) == {
        "type": "array",
        "prefixItems": [{"type": "integer"}] * 3,
        "items": False,
        "minItems": 1,
        "maxItems": 2,
    }


def test_prefix_validator_re_encodes_in_openapi_31() -> None:
    """OpenAPI 3.1 gets the same keywords and decodes back to the same acceptance."""
    original = from_openapi(_prefix_document(3, minItems=1, maxItems=2))

    encoded = to_openapi(original, openapi_version="3.1.0")

    assert encoded == {
        "type": "array",
        "prefixItems": [{"type": "integer"}] * 3,
        "items": False,
        "minItems": 1,
        "maxItems": 2,
    }
    again = from_openapi(encoded)
    for instance in _ARRAYS:
        for schema in (original, again):
            try:
                schema(instance)
                accepted = True
            except Invalid:
                accepted = False
            assert accepted is jsonschema.Draft202012Validator(encoded).is_valid(
                instance,
            )


def test_prefix_validator_in_openapi_31_leaves_an_empty_prefix_out() -> None:
    """prefixItems must not be an empty array, so an impossible empty prefix omits it."""
    original = from_openapi(
        {"type": "array", "prefixItems": [], "items": False, "minItems": 1},
    )

    encoded = to_openapi(original, openapi_version="3.1.0")

    assert encoded == {"type": "array", "items": False, "minItems": 1}


def test_prefix_validator_in_openapi_30_keeps_the_length_and_reports_the_loss() -> None:
    """OpenAPI 3.0 has no prefixItems: the range survives, the positions are reported."""
    original = from_openapi(_prefix_document(3, minItems=1))

    assert to_openapi(original, openapi_version="3.0") == {
        "type": "array",
        "minItems": 1,
        "maxItems": 3,
        "items": {},
    }
    with pytest.raises(SchemaError, match="prefixItems"):
        to_openapi(original, openapi_version="3.0", strict=True)

    empty = from_openapi(
        {"type": "array", "prefixItems": [], "items": False, "minItems": 1},
    )
    assert to_openapi(empty, openapi_version="3.0", strict=True) == {
        "type": "array",
        "minItems": 1,
        "maxItems": 0,
        "items": {},
    }


def test_prefix_validator_without_a_minimum_leaves_min_items_out_of_openapi() -> None:
    """A range that starts at zero needs no minItems in either OpenAPI version."""
    original = from_openapi(_prefix_document(2))

    assert to_openapi(original, openapi_version="3.0") == {
        "type": "array",
        "maxItems": 2,
        "items": {},
    }
    assert to_openapi(original, openapi_version="3.1.0") == {
        "type": "array",
        "prefixItems": [{"type": "integer"}] * 2,
        "items": False,
    }


def _doubling_chain(levels: int) -> dict[str, Any]:
    """A document whose definitions each name the one before them twice."""
    definitions: dict[str, Any] = {"level0": {"type": "integer"}}
    for level in range(1, levels + 1):
        previous = {"$ref": f"#/$defs/level{level - 1}"}
        definitions[f"level{level}"] = {"allOf": [previous, previous]}

    return {
        "$defs": definitions,
        "type": "object",
        "properties": {"n": {"$ref": f"#/$defs/level{levels}", "default": 1}},
    }


def test_a_default_behind_a_doubling_reference_chain_is_not_checked() -> None:
    """A schema that is exponential to validate does not make decoding exponential."""
    # Thirty levels would be 2**30 validator calls if the default were checked.
    schema = from_json_schema(_doubling_chain(30))

    # The default is not carried, so an absent key stays absent.
    assert schema({}) == {}


def test_a_default_behind_a_short_reference_chain_is_still_filled_in() -> None:
    """A reference that stays within the budget keeps its valid default."""
    schema = from_json_schema(_doubling_chain(3))

    assert schema({}) == {"n": 1}


def test_a_default_behind_a_dangling_reference_is_refused_by_the_decoder() -> None:
    """A reference that resolves nowhere is still the decoder's error to raise."""
    document = {
        "type": "object",
        "properties": {"n": {"$ref": "#/$defs/missing", "default": 1}},
    }

    with pytest.raises(SchemaError):
        from_json_schema(document)


@pytest.mark.parametrize(
    "array",
    [
        pytest.param(
            {
                "prefixItems": [{"$ref": "#/$defs/a"}, {"$ref": "#/$defs/b"}],
                "items": False,
            },
            id="prefix_items",
        ),
        pytest.param({"items": {"$ref": "#/$defs/a"}}, id="items"),
    ],
)
def test_array_checks_judge_the_array_before_defaults_are_filled_in(
    array: dict[str, Any],
) -> None:
    """``uniqueItems`` and ``contains`` see the items as they came in."""
    definitions = {
        "a": {"type": "object", "properties": {"x": {"type": "integer", "default": 1}}},
        "b": {"type": "object", "properties": {"x": {"type": "integer", "default": 1}}},
    }
    unique = {"$defs": definitions, "type": "array", **array, "uniqueItems": True}
    contains = {
        "$defs": definitions,
        "type": "array",
        **array,
        "contains": {"type": "object", "required": ["x"]},
    }

    # Distinct as given; alike only once the default is filled in.
    distinct = [{}, {"x": 1}]
    assert jsonschema.Draft202012Validator(unique).is_valid(distinct)
    assert from_json_schema(unique)(distinct) == [{"x": 1}, {"x": 1}]

    # No item has ``x`` as given, so nothing satisfies ``contains``.
    assert not jsonschema.Draft202012Validator(contains).is_valid([{}, {}])
    with pytest.raises(Invalid):
        from_json_schema(contains)([{}, {}])


def test_a_length_beside_a_decoded_prefix_keeps_the_tighter_bound() -> None:
    """Re-encoding intersects the bounds of a ``Length`` with those the prefix has."""
    decoded = from_json_schema(
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}] * 3,
            "items": False,
            "maxItems": 1,
        }
    )
    schema = Schema(All(decoded, Length(max=2)))

    with pytest.raises(Invalid):
        schema([1, 2])
    assert to_json_schema(schema)["maxItems"] == 1
    assert to_openapi(schema, openapi_version="3.1.0")["maxItems"] == 1


def test_a_default_holding_a_reference_like_key_does_not_break_decoding() -> None:
    """Literal data with a ``$ref`` key that points nowhere is not a decode error."""
    document = {
        "type": "object",
        "properties": {
            "link": {"type": "object", "default": {"$ref": "#/nowhere"}},
        },
    }

    # The default is data, not a reference, and a valid one: it is filled in.
    assert from_json_schema(document)({}) == {"link": {"$ref": "#/nowhere"}}


def test_a_default_behind_a_wide_node_reached_many_times_is_not_checked() -> None:
    """A wide definition named over and over is charged for its width each time."""
    wide = {"anyOf": [{"type": "integer"}] * 2_000}
    document = {
        "$defs": {"wide": wide},
        "type": "object",
        "properties": {
            "n": {"allOf": [{"$ref": "#/$defs/wide"}] * 50, "default": 1},
        },
    }

    assert from_json_schema(document)({}) == {}


def test_a_long_default_is_not_matched_against_a_pattern_while_decoding() -> None:
    """A pattern that is slow on a long string never sees a long default."""
    document = {
        "type": "object",
        "properties": {
            "s": {
                "type": "string",
                "pattern": "^a+aa+$",
                "default": "a" * 50_000 + "!",
            },
        },
    }

    # Matching this default would take time quadratic in its length.
    assert from_json_schema(document)({}) == {}


@pytest.mark.parametrize(
    "default",
    [
        pytest.param(list(range(300)), id="long_list"),
        pytest.param({str(index): index for index in range(200)}, id="wide_object"),
        pytest.param([["x" * 10] * 10] * 10, id="nested"),
    ],
)
def test_a_large_default_is_not_carried(default: object) -> None:
    """A default past the size limit is left out without being checked."""
    document = {"type": "object", "properties": {"v": {"default": default}}}

    assert from_json_schema(document)({}) == {}


def test_a_modest_default_is_still_checked_and_filled_in() -> None:
    """An ordinary list or object default is within the limit."""
    default = {"tags": ["a", "b"], "retries": 3, "nested": {"on": True}}
    document = {"type": "object", "properties": {"v": {"default": default}}}

    assert from_json_schema(document)({}) == {"v": default}


def _scope() -> dict[object, object]:
    """Build a scope body with a Self in a mapping value, under an ``Any``."""
    return {Optional("n"): AnyOf(int, Self)}


def _nested_values() -> list[object]:
    """Build values three levels deep: chains of mappings, lists and pairs."""
    values: list[object] = [None, "s", 1, {}, []]
    for _ in range(3):
        values = [
            *values,
            *({key: value} for key in ("a", "n", "i") for value in values),
            *([value] for value in values),
            *([value, 1] for value in values),
            *([1, value] for value in values),
        ]
    return values


def _accepts(schema: Schema, value: object) -> bool:
    """Whether the schema accepts the value."""
    try:
        schema(value)
    except Invalid:
        return False
    return True


_HOISTED_ROUND_TRIPS = {
    "mapping_value": Schema({Optional("a"): Schema(_scope())}),
    "sequence_element": Schema({Optional("a"): [Schema(_scope())]}),
    "any": Schema({Optional("a"): AnyOf(Schema(_scope()), int)}),
    "maybe": Schema({Optional("a"): Maybe(_scope())}),
    "msg": Schema({Optional("a"): Msg(_scope(), "message")}),
    "exact_sequence_position": Schema({Optional("a"): ExactSequence([_scope(), int])}),
    "two_levels": Schema(
        {
            Optional("a"): Schema(
                {Optional("n"): AnyOf(int, Self), Optional("i"): Schema(_scope())}
            )
        }
    ),
    "root_beside_nested": Schema(
        {Optional("a"): Schema(_scope()), Optional("n"): AnyOf(int, Self)}
    ),
}


@pytest.mark.parametrize(
    "schema", _HOISTED_ROUND_TRIPS.values(), ids=list(_HOISTED_ROUND_TRIPS)
)
def test_a_hoisted_self_survives_the_round_trip(schema: Schema) -> None:
    """The decoded schema accepts and rejects what the original does, nested values included."""
    decoded = from_json_schema(to_json_schema(schema))
    reencoded = jsonschema.Draft202012Validator(to_json_schema(decoded))

    verdicts = []
    for value in _nested_values():
        expected = _accepts(schema, value)
        assert _accepts(decoded, value) is expected, value
        if expected:
            assert reencoded.is_valid(value), value
        verdicts.append(expected)

    assert verdicts.count(True) >= 3
    assert verdicts.count(False) >= 3


def test_a_document_with_a_recursive_definition_is_decoded() -> None:
    """A ``$ref`` into ``$defs`` that refers to itself ties the knot at every depth."""
    document = to_json_schema(
        Schema({"schema": {str: Schema(AnyOf(Match(r"^str$"), {str: Self}))}})
    )
    decoded = from_json_schema(document)

    assert _accepts(decoded, {"schema": {"a": "str", "b": {"c": {"d": "str"}}}})
    assert not _accepts(decoded, {"schema": {"a": {"b": {"c": "nope"}}}})


_INTEGER = {"type": "integer"}

# Documents whose objects sit under a combinator, where JSON Schema leaves them
# open. Each decodes to exactly what the reference validator accepts.
_OPEN_UNDER_A_COMBINATOR = {
    "not over a property set": {
        "type": "object",
        "not": {"properties": {"a": _INTEGER}},
    },
    "oneOf whose branches both match": {
        "type": "object",
        "oneOf": [{"properties": {"a": _INTEGER}}, {"properties": {"b": _INTEGER}}],
    },
    "allOf of property sets": {
        "allOf": [
            {"properties": {"a": _INTEGER}, "required": ["a"]},
            {"properties": {"b": _INTEGER}, "required": ["b"]},
        ],
    },
    "anyOf complex": {
        "anyOf": [
            {"properties": {"a": _INTEGER}, "required": ["a"]},
            {"properties": {"b": {"type": "string"}}, "required": ["b"]},
        ],
    },
    "object nested inside a not branch": {
        "type": "object",
        "not": {"properties": {"n": {"type": "object", "properties": {"x": _INTEGER}}}},
    },
    "explicit additionalProperties under allOf": {
        "allOf": [{"properties": {"a": _INTEGER}, "additionalProperties": False}],
    },
    "explicit additionalProperties under not": {
        "not": {"properties": {"a": _INTEGER}, "additionalProperties": False},
    },
    "items written as an anyOf": {
        "type": "array",
        "items": {"anyOf": [{"properties": {"a": _INTEGER}}, {"type": "null"}]},
    },
    "contains capped by maxContains": {
        "type": "array",
        "contains": {"properties": {"a": _INTEGER}},
        "maxContains": 1,
    },
}

_OBJECT_INSTANCES: list[Any] = [
    {},
    {"a": 1},
    {"b": 1},
    {"b": "x"},
    {"a": "x"},
    {"a": 1, "b": 1},
    {"a": 1, "b": "x"},
    {"a": 1, "c": 1},
    {"n": {"x": 1}},
    {"n": {"y": 1}},
    {"n": {"x": "s"}},
    [],
    [None],
    [{"a": 1}],
    [{"a": 1, "z": 1}],
    [{"a": 1}, {"b": 1}],
    [{"a": 1}, {"a": 2}],
    [{"a": "x"}, {"a": "y"}],
]


@pytest.mark.parametrize(
    "document",
    _OPEN_UNDER_A_COMBINATOR.values(),
    ids=list(_OPEN_UNDER_A_COMBINATOR),
)
def test_objects_under_a_combinator_decode_open(document: dict[str, Any]) -> None:
    """An object inside a combinator subtree accepts exactly what the reference does."""
    _agrees_with_reference(document, _OBJECT_INSTANCES)


def test_not_over_a_property_set_rejects_an_undeclared_key() -> None:
    """``not`` over an open property set rejects ``{"b": 1}``, the former widening."""
    schema = from_json_schema(
        {"type": "object", "not": {"properties": {"a": _INTEGER}}},
    )

    assert not _accepts(schema, {"b": 1})
    assert schema({"a": "x"}) == {"a": "x"}


def test_oneof_rejects_a_value_both_open_branches_accept() -> None:
    """``{"a": 1}`` matches both open ``oneOf`` branches, so it is rejected."""
    schema = from_json_schema(
        {
            "type": "object",
            "oneOf": [
                {"properties": {"a": _INTEGER}},
                {"properties": {"b": _INTEGER}},
            ],
        },
    )

    assert not _accepts(schema, {"a": 1})
    assert schema({"a": 1, "b": "x"}) == {"a": 1, "b": "x"}


def test_top_level_property_set_stays_closed() -> None:
    """Outside any combinator a declared property set still rejects an undeclared key."""
    schema = from_json_schema(
        {"properties": {"a": _INTEGER, "n": {"properties": {"x": _INTEGER}}}},
    )

    assert schema({"a": 1, "n": {"x": 1}}) == {"a": 1, "n": {"x": 1}}
    assert not _accepts(schema, {"b": 1})
    assert not _accepts(schema, {"n": {"y": 1}})


def test_closed_base_admits_the_names_its_branches_declare() -> None:
    """A base beside ``allOf`` admits the branch's names and stays closed to the rest."""
    schema = from_json_schema(
        {
            "properties": {"bar": _INTEGER},
            "required": ["bar"],
            "allOf": [{"properties": {"foo": {"type": "string"}}, "required": ["foo"]}],
        },
    )

    assert schema({"foo": "x", "bar": 2}) == {"foo": "x", "bar": 2}
    assert not _accepts(schema, {"foo": 1, "bar": 2})
    assert not _accepts(schema, {"foo": "x", "bar": 2, "baz": 3})


def test_closed_base_follows_nested_branches_and_references() -> None:
    """Names reached through nested combinators, ``required`` and ``$ref`` are admitted."""
    schema = from_json_schema(
        {
            "$defs": {"A": {"properties": {"a": _INTEGER}}},
            "properties": {"b": _INTEGER},
            "anyOf": [
                {"oneOf": [{"$ref": "#/$defs/A"}, {"required": ["c"]}]},
                {"$ref": "#/$defs/A"},
            ],
        },
    )

    assert schema({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    assert schema({"b": 2, "c": 3}) == {"b": 2, "c": 3}
    assert not _accepts(schema, {"a": 1, "d": 4})


def test_closed_base_does_not_admit_names_from_a_not_sibling() -> None:
    """A name only a ``not`` sibling declares stays undeclared on the closed base."""
    schema = from_json_schema(
        {
            "properties": {"b": _INTEGER},
            "not": {"properties": {"c": {"type": "string"}}, "required": ["c"]},
        },
    )

    assert schema({"b": 1}) == {"b": 1}
    assert not _accepts(schema, {"c": 1})


@pytest.mark.parametrize(
    "branch",
    [
        {"additionalProperties": True},
        {"additionalProperties": _INTEGER},
        {"propertyNames": {"maxLength": 3}},
    ],
    ids=["additionalProperties true", "additionalProperties schema", "propertyNames"],
)
def test_closed_base_opens_when_a_branch_admits_unlisted_names(
    branch: dict[str, Any],
) -> None:
    """A branch that admits names it does not list leaves the base open, like the spec."""
    document = {"properties": {"b": _INTEGER}, "allOf": [branch]}
    _agrees_with_reference(document, [{"b": 1}, {"b": "x"}, {"c": 1}, {"long": 1}])


def test_closed_base_stays_closed_beside_a_branch_that_filters_its_own_names() -> None:
    """``propertyNames`` beside ``additionalProperties: false`` admits no new names."""
    schema = from_json_schema(
        {
            "properties": {"b": _INTEGER},
            "anyOf": [
                True,
                {
                    "additionalProperties": False,
                    "propertyNames": {"maxLength": 3},
                    "properties": {"a": {}},
                },
            ],
        },
    )

    assert schema({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    assert not _accepts(schema, {"extra": 1})


def test_reference_beside_only_annotations_fills_its_defaults() -> None:
    """A ``$ref`` next to ``title`` or ``description`` feeds no check, so defaults fill."""
    schema = from_json_schema(
        {
            "$defs": {"D": _DEFAULTED_A},
            "$ref": "#/$defs/D",
            "title": "T",
            "description": "d",
        },
    )

    assert schema({}) == {"a": 1}


def test_closed_base_ignores_object_keywords_a_branch_does_not_apply() -> None:
    """A boolean branch, or one whose ``type`` skips object keywords, admits no names."""
    schema = from_json_schema(
        {
            "properties": {"b": _INTEGER},
            "anyOf": [True, {"type": "string", "properties": 5, "required": 5}],
        },
    )

    assert schema({"b": 1}) == {"b": 1}
    assert not _accepts(schema, {"c": 1})


@pytest.mark.parametrize(
    ("budget", "closed"),
    [(0, False), (2, False), (3, True)],
    ids=["out while walking", "out on the names", "enough"],
)
def test_closed_base_reads_open_once_the_branch_budget_runs_out(
    monkeypatch: pytest.MonkeyPatch,
    budget: int,
    closed: bool,  # noqa: FBT001
) -> None:
    """Past the branch-name budget a base reads open, the spec's reading, never wider."""
    monkeypatch.setattr(decoder_module, "_BRANCH_NAME_BUDGET", budget)
    document = {
        "properties": {"b": _INTEGER},
        "allOf": [{"properties": {"c": _INTEGER, "d": _INTEGER}}],
    }
    schema = from_json_schema(document)

    # One branch walked plus two names admitted: three units of budget.
    assert _accepts(schema, {"b": 1, "c": 2, "d": 3})
    assert _accepts(schema, {"e": 1}) is not closed
    assert not _accepts(schema, {"c": "x"})


def test_branch_budget_charges_every_repeated_required_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``required`` list repeating one name costs one unit per entry, not one in all."""
    monkeypatch.setattr(decoder_module, "_BRANCH_NAME_BUDGET", 5)
    schema = from_json_schema(
        {"properties": {"b": _INTEGER}, "allOf": [{"required": ["c"] * 5}]},
    )

    # One branch plus five entries is six units: over the budget, so it reads open.
    assert _accepts(schema, {"c": 1, "e": 1})
    assert not _accepts(schema, {"b": "x", "c": 1})


def test_branch_budget_charges_a_queued_branch_list_before_copying_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nested branch list is paid for when queued, even if the walk stops early."""
    monkeypatch.setattr(decoder_module, "_BRANCH_NAME_BUDGET", 4)
    early_out = [True, True, True, {"additionalProperties": True}]
    schema = from_json_schema(
        {
            "properties": {
                "first": {
                    "properties": {"b": _INTEGER},
                    "allOf": [{"allOf": early_out}],
                },
                "second": {
                    "properties": {"b": _INTEGER},
                    "allOf": [{"required": ["c"]}],
                },
            },
        },
    )

    # The first object spent one unit on its branch and four on the queued list,
    # so the budget is gone before the second object asks, and it reads open.
    assert _accepts(schema, {"second": {"c": 1, "e": 1}})


def test_each_reference_resolves_once_per_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pointer followed by many closed objects' walks is resolved a single time."""
    resolved: list[str] = []
    resolve = decoder_module._resolve_pointer

    def counting(ref: str, root: dict[str, Any]) -> Any:
        resolved.append(ref)
        return resolve(ref, root)

    monkeypatch.setattr(decoder_module, "_resolve_pointer", counting)
    shared = {"properties": {"b": _INTEGER}, "allOf": [{"$ref": "#/$defs/base"}]}
    from_json_schema(
        {
            "$defs": {"base": {"properties": {"c": _INTEGER}}},
            "properties": {"x": shared, "y": dict(shared), "z": dict(shared)},
        },
    )

    assert resolved == ["#/$defs/base"]


def test_branch_budget_runs_out_on_a_queued_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Following a ``$ref`` costs a unit too; with none left the base reads open."""
    monkeypatch.setattr(decoder_module, "_BRANCH_NAME_BUDGET", 1)
    schema = from_json_schema(
        {
            "$defs": {"A": {"properties": {"a": _INTEGER}}},
            "properties": {"b": _INTEGER},
            "allOf": [{"$ref": "#/$defs/A"}],
        },
    )

    assert _accepts(schema, {"b": 1, "e": 1})
    assert not _accepts(schema, {"b": "x"})


def test_repeated_type_entries_decode_the_node_once_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``type`` list repeating ``object`` decodes the object once, not per entry."""
    decoded: list[str] = []
    from_typed = decoder_module._from_typed

    def counting(node: dict[str, Any], ctx: Any) -> Any:
        decoded.append(node["type"])
        return from_typed(node, ctx)

    monkeypatch.setattr(decoder_module, "_from_typed", counting)
    schema = from_json_schema(
        {"type": ["object", "object", "null", "object"], "properties": {"a": _INTEGER}},
    )

    assert decoded.count("object") == 1
    assert schema({"a": 1}) == {"a": 1}
    assert schema(None) is None
    assert not _accepts(schema, {"a": "x"})


def test_spent_branch_budget_leaves_objects_without_combinators_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the budget is gone, a closed object with no combinator still stays closed."""
    monkeypatch.setattr(decoder_module, "_BRANCH_NAME_BUDGET", 0)
    schema = from_json_schema(
        {
            "properties": {
                "spent": {
                    "properties": {"b": _INTEGER},
                    "allOf": [{"required": ["c"]}],
                },
                "plain": {"properties": {"b": _INTEGER}},
            },
        },
    )

    assert schema({"plain": {"b": 1}}) == {"plain": {"b": 1}}
    assert not _accepts(schema, {"plain": {"e": 1}})


_DEFAULTED_A: dict[str, Any] = {"properties": {"a": {**_INTEGER, "default": 1}}}


@pytest.mark.parametrize(
    "document",
    [
        {"allOf": [_DEFAULTED_A, {"required": ["a"]}]},
        {"oneOf": [_DEFAULTED_A, {"properties": {"a": {"type": "string"}}}]},
        {"required": ["a"], "anyOf": [_DEFAULTED_A]},
        {
            "properties": {"x": {"allOf": [_DEFAULTED_A, {"required": ["a"]}]}},
            "additionalProperties": True,
        },
        {"$defs": {"D": _DEFAULTED_A}, "$ref": "#/$defs/D", "required": ["a"]},
        {
            "$defs": {"D": _DEFAULTED_A},
            "properties": {"x": {"$ref": "#/$defs/D", "required": ["a"]}},
            "additionalProperties": True,
        },
    ],
    ids=[
        "allOf",
        "oneOf",
        "anyOf into the node's required",
        "nested allOf",
        "$ref beside required",
        "nested $ref beside required",
    ],
)
def test_chained_default_never_satisfies_another_check(
    document: dict[str, Any],
) -> None:
    """A default whose output feeds another check is left out, so it meets no ``required``."""
    _agrees_with_reference(
        document,
        [{}, {"b": 1}, {"a": 1}, {"a": "x"}, {"x": {}}, {"x": {"a": 1}}],
    )


def test_default_under_a_combinator_is_not_filled_in() -> None:
    """The default only fills the output outside a combinator; inside one it is left out."""
    schema = from_json_schema({"anyOf": [_DEFAULTED_A]})

    assert schema({}) == {}


@pytest.mark.parametrize(
    "document",
    [
        {"properties": {"a": {"default": 1}, "b": {}}, "minProperties": 2},
        {"properties": {"a": {"default": 1}, "b": {}}, "maxProperties": 1},
        {
            "properties": {"a": {"default": 1}},
            "allOf": [{"properties": {"b": {}}}],
            "minProperties": 2,
        },
    ],
    ids=["minProperties", "maxProperties", "minProperties beside allOf"],
)
def test_property_count_ignores_a_filled_in_default(document: dict[str, Any]) -> None:
    """``minProperties`` and ``maxProperties`` count the instance, not its defaults."""
    _agrees_with_reference(document, [{}, {"a": 1}, {"b": 1}, {"a": 1, "b": 1}])


def test_default_behind_a_lone_reference_is_filled_in() -> None:
    """A ``$ref`` with no sibling keyword feeds no other check, so its default fills."""
    schema = from_json_schema({"$defs": {"D": _DEFAULTED_A}, "$ref": "#/$defs/D"})

    assert schema({}) == {"a": 1}


_CLOSED_Y: dict[str, Any] = {
    "type": "object",
    "properties": {"y": {}},
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    "document",
    [
        {"allOf": [{"properties": {"x": _CLOSED_Y}}]},
        {"anyOf": [{"properties": {"x": _CLOSED_Y}}]},
        {"properties": {"x": _CLOSED_Y}, "additionalProperties": True},
        {"allOf": [{"properties": {"x": {"properties": {"z": _CLOSED_Y}}}}]},
        {
            "allOf": [{"properties": {"x": {"$ref": "#/$defs/C"}}}],
            "$defs": {"C": _CLOSED_Y},
        },
        {
            "allOf": [
                {
                    "properties": {
                        "x": {
                            "properties": {"y": {}},
                            "propertyNames": {"maxLength": 1},
                        },
                    },
                },
            ],
        },
    ],
    ids=[
        "allOf",
        "anyOf",
        "additionalProperties true parent",
        "two levels down",
        "through a reference",
        "propertyNames",
    ],
)
def test_closed_object_stays_closed_inside_an_open_parent(
    document: dict[str, Any],
) -> None:
    """An open parent's ``extra`` never reaches a nested object that closes itself."""
    _agrees_with_reference(
        document,
        [
            {"x": {"y": 1}},
            {"x": {"y": 1, "extra": 1}},
            {"x": {"z": {"y": 1}}},
            {"x": {"z": {"y": 1, "extra": 1}}},
        ],
    )


def test_reference_decodes_closed_outside_and_open_inside_a_combinator() -> None:
    """One ``$defs`` target reads closed beside a property and open under ``not``."""
    schema = from_json_schema(
        {
            "$defs": {"A": {"properties": {"a": _INTEGER}}},
            "properties": {
                "r": {"$ref": "#/$defs/A"},
                "s": {"not": {"$ref": "#/$defs/A"}},
            },
        },
    )

    assert schema({"r": {"a": 1}, "s": {"a": "x"}}) == {
        "r": {"a": 1},
        "s": {"a": "x"},
    }
    assert not _accepts(schema, {"r": {"a": 1, "q": 1}})
    assert not _accepts(schema, {"s": {"q": 1}})


def test_recursive_reference_through_a_combinator_reads_open_below_it() -> None:
    """A ``$ref "#"`` under ``anyOf`` decodes the root again, open, and still recurses."""
    schema = from_json_schema(
        {
            "properties": {
                "a": _INTEGER,
                "n": {"anyOf": [{"$ref": "#"}, {"type": "null"}]},
            },
        },
    )

    nested = {"a": 1, "n": {"a": 2, "q": 1, "n": {"a": 3, "n": None}}}
    assert schema(nested) == nested
    assert not _accepts(schema, {"a": 1, "q": 1})
    assert not _accepts(schema, {"a": 1, "n": {"a": "x"}})
