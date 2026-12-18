"""Tests for to_openapi(): the OpenAPI Schema object shape.

Most cases are differential: the same schema is built in both libraries, converted
by each (in both OpenAPI 3.0 and 3.1 modes), and the output compared, so probatio
stays a drop-in for voluptuous-openapi where the oracle is correct. Where probatio
deliberately emits correct OpenAPI the oracle gets wrong (an ``anyOf`` with an open
or nullable branch, the widened constraint validators), the expected output is
asserted directly instead, and ``test_openapi_oracle.py`` covers it property-based
against the ``openapi-schema-validator`` reference implementation.
"""

from __future__ import annotations

import collections
import itertools
import json
import os
import re
import subprocess
import sys
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from typing import TYPE_CHECKING, Any, TypeVar

import jsonschema
import pytest
import voluptuous
import voluptuous_openapi
from openapi_schema_validator import OAS30Validator, OAS31Validator
from voluptuous_openapi import OpenApiVersion

import probatio
from probatio import (
    UNSUPPORTED,
    UUID,
    All,
    Alpha,
    AsDate,
    AsDatetime,
    AsTime,
    Base64,
    Contains,
    Date,
    Datetime,
    DefaultTo,
    Email,
    ExactSequence,
    Fqdn,
    FqdnUrl,
    FromEpoch,
    Hostname,
    IPAddress,
    IPv4Address,
    IPv6Address,
    Maybe,
    MultipleOf,
    NonEmpty,
    Percentage,
    Port,
    Schema,
    Secret,
    Slug,
    Time,
    Url,
    to_openapi,
)
from probatio.codecs._shared import COMPONENTS_POINTER, same_up_to_references
from tests.codecs import call_overrides
from tests.strategies import canonical_openapi

if TYPE_CHECKING:
    from collections.abc import Callable

_ORACLE_VERSION = {"3.0": OpenApiVersion.V3, "3.1.0": OpenApiVersion.V3_1}
_REFERENCE_VALIDATOR = {"3.0": OAS30Validator, "3.1.0": OAS31Validator}


class _Switch(Enum):
    """An enum whose value Python equates with ``True``."""

    ON = 1


class Color(Enum):
    """A string-valued enum, exercised by both libraries identically."""

    RED = "red"
    BLUE = "blue"


def build(lib: Any) -> dict[str, Any]:
    """Build a matrix of equivalent schemas, keyed by case name, in one library."""
    return {
        "str": lib.Schema(str),
        "int": lib.Schema(int),
        "float": lib.Schema(float),
        "bool": lib.Schema(bool),
        "none": lib.Schema(None),
        "datetime": lib.Schema(lib.Datetime()),
        "email": lib.Schema(lib.Email),
        "url": lib.Schema(lib.Url),
        "fqdnurl": lib.Schema(lib.FqdnUrl),
        "in_str": lib.Schema(lib.In(["a", "b"])),
        "in_int": lib.Schema(lib.In([1, 2])),
        "range": lib.Schema(lib.All(int, lib.Range(min=1, max=10))),
        "range_excl": lib.Schema(
            lib.All(
                int, lib.Range(min=1, max=10, min_included=False, max_included=False)
            ),
        ),
        "clamp": lib.Schema(lib.All(int, lib.Clamp(min=0, max=9))),
        "length": lib.Schema(lib.All(str, lib.Length(min=1, max=5))),
        "match": lib.Schema(lib.Match(r"^\d+$")),
        "coerce_int": lib.Schema(lib.Coerce(int)),
        "coerce_float": lib.Schema(lib.Coerce(float)),
        "any": lib.Schema(lib.Any(int, str)),
        "any_none": lib.Schema(lib.Any(int, None)),
        "any_three": lib.Schema(lib.Any(int, str, None)),
        "maybe": lib.Schema(lib.Maybe(int)),
        "range_min_only": lib.Schema(lib.All(int, lib.Range(min=1))),
        "range_max_only": lib.Schema(lib.All(int, lib.Range(max=10))),
        "length_min_only": lib.Schema(lib.All(str, lib.Length(min=1))),
        "length_max_only": lib.Schema(lib.All(str, lib.Length(max=5))),
        "all_merge": lib.Schema(lib.All(str, lib.Length(min=1))),
        "all_conflict": lib.Schema(lib.All(lib.Range(min=1), lib.Length(min=2))),
        "all_dup": lib.Schema(lib.All(int, int)),
        "all_open": lib.Schema(lib.All(dict, int)),
        "all_fallback": lib.Schema(lib.All(lib.Range(min=1), lib.Range(min=2))),
        "any_nested": lib.Schema(lib.Any(lib.Any(int, str), float)),
        "any_open": lib.Schema(lib.Any(dict, int)),
        "any_open_nullable": lib.Schema(lib.Any(dict, int, None)),
        "any_dup": lib.Schema(lib.Any(int, int)),
        "any_type_then_maybe": lib.Schema(lib.Any(int, lib.Maybe(int))),
        "any_maybe_then_type": lib.Schema(lib.Any(lib.Maybe(int), int)),
        "any_nested_nullable": lib.Schema(lib.Any(lib.Any(int, str, None), bool)),
        "any_enum_nullable_merge": lib.Schema(
            lib.Any(lib.In([0]), lib.Maybe(lib.In([1])))
        ),
        "in_none": lib.Schema(lib.In(["a", None])),
        "literal_str": lib.Schema("on"),
        "literal_int": lib.Schema(5),
        "list": lib.Schema([int]),
        "bare_dict": lib.Schema(dict),
        "bare_list": lib.Schema(list),
        "generic_list": lib.Schema(list[int]),
        "generic_set": lib.Schema(set[str]),
        "generic_tuple": lib.Schema(tuple[int, str]),
        "generic_dict": lib.Schema(dict[str, int]),
        "generic_dict_open": lib.Schema(dict[str, Any]),
        "generic_nested": lib.Schema(list[dict[str, int]]),
        "generic_dict_value": lib.Schema(dict[str, list[int]]),
        "generic_field": lib.Schema({lib.Required("xs"): list[int]}),
        "generic_frozenset_open": lib.Schema(frozenset[int]),
        "enum": lib.Schema(Color),
        "nonetype": lib.Schema(type(None)),
        "bare_object": lib.Schema(object),
        "mapping": lib.Schema(
            {lib.Required("name"): str, lib.Optional("age"): int},
        ),
        "mapping_meta": lib.Schema(
            {lib.Optional("port", default=8080, description="the port"): int},
        ),
        "extra_allow": lib.Schema({"a": int}, extra=lib.ALLOW_EXTRA),
        "type_key": lib.Schema({str: int}),
        "type_key_open": lib.Schema({str: dict}),
        "nested": lib.Schema({lib.Required("o"): {lib.Required("x"): int}}),
        "required_any": lib.Schema({lib.Required(lib.Any("a", "b")): str}),
        "required_any_object": lib.Schema({lib.Required(lib.Any("a", "b")): object}),
        "optional_any": lib.Schema({lib.Optional(lib.Any("a", "b")): str}),
    }


# These cases render correct OpenAPI that voluptuous-openapi gets wrong, so a
# comparison against the oracle is meaningless: an ``Any`` with an open-object
# branch keeps that branch (the oracle collapses the whole ``anyOf`` to the open
# object) and a nullable ``Any`` admits null with a dedicated branch (the oracle
# emits an inert top-level ``nullable``). A required ``Any`` key whose value is
# the wildcard ``object`` names each of its keys with an open schema; the oracle
# emits no properties, which is harmless in its open object but would make
# probatio's closed one unsatisfiable. A bare ``object`` is the empty schema, since
# it accepts any value, and a bare ``list`` has the empty schema as its items; the
# oracle renders the first as a JSON object and the second's items as strings,
# which rejects the scalars and the non-strings the validator accepts. A ``Match``
# carries ``type: string`` wherever it renders; the oracle types it only inside a
# property, so at the root its ``pattern`` constrains nothing but strings and the
# rest passes. An ``All`` whose ``Length`` has no sized sibling keeps the
# length's typed branches and intersects the rest with them
# (``All(Range(min=1), Length(min=2))`` satisfies nothing, and the document says
# so); the oracle merges the bounds raw, which constrains strings only. An ``All``
# of two ``Range`` that conflict keeps each typed ``number`` in its ``allOf``
# branch; the oracle leaves them bare, which lets a string through. A
# parameterized container renders as the schema it validates: ``tuple[int, str]``
# by position (the oracle renders an array of its first type, rejecting the
# declared ``str``), and ``frozenset[int]`` as an array of integers (the oracle
# leaves it open). ``All(dict, int)`` keeps both types in an ``allOf`` nothing satisfies,
# as no value is both; the oracle drops the open object and renders ``integer``,
# which accepts the ``1`` the schema rejects. They are asserted directly below,
# and the behavioral oracle in ``test_openapi_oracle.py`` covers them
# property-based.
_DIVERGING = frozenset(
    {
        "all_open",
        "any_three",
        "any_open",
        "any_open_nullable",
        "any_nested_nullable",
        "required_any_object",
        "bare_object",
        "bare_list",
        "match",
        "all_conflict",
        "all_fallback",
        "generic_tuple",
        "generic_frozenset_open",
    },
)
_CASES = [case for case in build(voluptuous) if case not in _DIVERGING]


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("case", _CASES)
def test_matches_voluptuous_openapi(case: str, version: str) -> None:
    """to_openapi matches convert() for every case, in both OpenAPI versions."""
    expected = voluptuous_openapi.convert(
        build(voluptuous)[case],
        openapi_version=_ORACLE_VERSION[version],
    )
    actual = to_openapi(build(probatio)[case], openapi_version=version)

    # ``to_openapi`` renders a closed mapping's ``additionalProperties`` and a
    # null enum member more correctly than the oracle; compare the rest.
    assert canonical_openapi(actual) == canonical_openapi(expected)


def test_a_fixed_tuple_renders_its_positions_on_openapi_31() -> None:
    """``tuple[int, str]`` is an exact pair, which 3.1 spells with ``prefixItems``."""
    document = to_openapi(Schema(tuple[int, str]), openapi_version="3.1.0")
    assert document == {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "items": False,
        "minItems": 2,
        "maxItems": 2,
    }


def test_a_fixed_tuple_keeps_its_length_on_openapi_30() -> None:
    """3.0 has no ``prefixItems``: the length stays, the positions open, strict refuses."""
    from probatio.error import SchemaError  # noqa: PLC0415

    document = to_openapi(Schema(tuple[int, str]), openapi_version="3.0")
    assert document == {"type": "array", "minItems": 2, "maxItems": 2, "items": {}}
    with pytest.raises(SchemaError, match="per-position types"):
        to_openapi(Schema(tuple[int, str]), openapi_version="3.0", strict=True)


def test_frozenset_renders_as_an_array_of_its_items() -> None:
    """``frozenset[int]`` validates its items, so the document names them."""
    assert to_openapi(Schema(frozenset[int])) == {
        "type": "array",
        "items": {"type": "integer"},
    }


@pytest.mark.parametrize("alias", [list[...], tuple[...]], ids=["list", "tuple"])
def test_an_alias_naming_no_item_type_renders_a_plain_array(alias: object) -> None:
    """``list[...]`` names no type: a plain array, not a crash."""
    assert to_openapi(Schema(alias)) == {"type": "array", "items": {}}


def test_a_required_wildcard_any_key_names_its_keys_openly() -> None:
    """The names stay allowed with open schemas; omitting them would forbid them.

    voluptuous-openapi emits no properties for ``Required(Any("a", "b")): object``,
    which its open object tolerates. probatio closes the object, so the same
    omission plus the ``anyOf`` demanding a name would be a document nothing
    satisfies, while validation accepts ``{"a": 1}``.
    """
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Required  # noqa: PLC0415

    schema = Schema({Required(AnyKey("a", "b")): object})
    result = to_openapi(schema)

    assert result["properties"] == {"a": {}, "b": {}}
    assert result["anyOf"] == [{"required": ["a"]}, {"required": ["b"]}]
    assert schema({"a": 1}) == {"a": 1}
    assert jsonschema.Draft202012Validator(result).is_valid({"a": 1})


def test_any_with_null_branch_admits_null_directly() -> None:
    """Any(int, str, None) renders a dedicated null branch, not an inert nullable.

    voluptuous-openapi hangs the null on a top-level ``nullable``, which an ``anyOf``
    ignores (each branch decides its own nullability). probatio adds a branch that
    actually accepts null: ``type: null`` on 3.1, the nullable-object idiom on 3.0.
    """
    schema = Schema(probatio.Any(int, str, None))
    assert to_openapi(schema, openapi_version="3.1.0") == {
        "anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}],
    }
    assert to_openapi(schema, openapi_version="3.0") == {
        "anyOf": [
            {"type": "integer"},
            {"type": "string"},
            {"type": "object", "nullable": True, "description": "Must be null"},
        ],
    }


def test_any_with_open_object_keeps_all_branches() -> None:
    """Any(dict, int) keeps both branches instead of collapsing to the open object.

    voluptuous-openapi short-circuits the whole ``anyOf`` to the open object as soon
    as one branch is open, dropping the ``int`` branch. probatio keeps every branch,
    so the ``anyOf`` still documents the alternatives.
    """
    assert to_openapi(Schema(probatio.Any(dict, int))) == {
        "anyOf": [
            {"type": "object", "additionalProperties": True},
            {"type": "integer"},
        ],
    }


def test_any_open_and_nullable_keeps_the_open_branch_and_admits_null() -> None:
    """Any(dict, int, None) keeps the open branch and adds a dedicated null branch."""
    schema = Schema(probatio.Any(dict, int, None))
    assert to_openapi(schema, openapi_version="3.1.0") == {
        "anyOf": [
            {"type": "object", "additionalProperties": True},
            {"type": "integer"},
            {"type": "null"},
        ],
    }
    assert to_openapi(schema, openapi_version="3.0") == {
        "anyOf": [
            {"type": "object", "additionalProperties": True},
            {"type": "integer"},
            {"type": "object", "nullable": True, "description": "Must be null"},
        ],
    }


def test_nested_nullable_any_flattens_and_admits_null_once() -> None:
    """Any(Any(int, str, None), bool) flattens to one anyOf with a single null branch."""
    schema = Schema(probatio.Any(probatio.Any(int, str, None), bool))
    assert to_openapi(schema, openapi_version="3.1.0") == {
        "anyOf": [
            {"type": "integer"},
            {"type": "string"},
            {"type": "null"},
            {"type": "boolean"},
        ],
    }
    assert to_openapi(schema, openapi_version="3.0") == {
        "anyOf": [
            {"type": "integer"},
            {"type": "string"},
            {"type": "boolean"},
            {"type": "object", "nullable": True, "description": "Must be null"},
        ],
    }


def test_unrecognized_value_is_open() -> None:
    """An unrecognized, non-callable value renders as an open schema."""
    assert to_openapi(Schema(object())) == {}


def test_signatureless_builtin_type_does_not_leak() -> None:
    """A builtin type with no introspectable signature falls back, not crashes.

    ``inspect.signature(bytes)`` raises ValueError; voluptuous-openapi leaks it.
    Probatio must keep the codec leak-free and render an open schema instead. Found
    by the atheris fuzz harness.
    """
    assert to_openapi(Schema(bytes)) == {}


def test_merging_enums_with_unhashable_members_does_not_leak() -> None:
    """Same-typed enum branches with list members merge and dedup without a TypeError."""
    schema = Schema(probatio.Any(probatio.In([[1, 2]]), probatio.In([[1, 2], [3, 4]])))
    # The duplicate [1, 2] is dropped; order is preserved (no set involved).
    assert to_openapi(schema) == {"enum": [[1, 2], [3, 4]]}


def test_merging_enums_a_custom_serializer_fills_with_sets_does_not_leak() -> None:
    """Enum members with no hashable JSON key still dedup, by comparing them."""

    def serializer(node: object) -> object:
        """Render each In as an enum of sets, which have no hashable key."""
        if isinstance(node, probatio.In):
            return {"enum": [set(member) for member in node.container]}
        return UNSUPPORTED

    schema = Schema(probatio.Any(probatio.In(["a"]), probatio.In(["b", "a"])))

    assert to_openapi(schema, custom_serializer=serializer) == {"enum": [{"a"}, {"b"}]}


def test_merging_hashable_enums_dedups() -> None:
    """Merged hashable enum branches drop duplicates, matching the oracle's set merge."""
    schema = Schema(probatio.Any(probatio.In(["a", "b"]), probatio.In(["b", "c"])))
    result = to_openapi(schema)
    assert result["type"] == "string"
    assert sorted(result["enum"]) == ["a", "b", "c"]


def test_multi_item_array() -> None:
    """A multi-element list means each item matches any of the element schemas.

    ``Schema([int, str])`` accepts a list whose elements are each an int or a
    string, so it renders as an ``anyOf`` item schema, not a positional ``items``
    array (which would constrain by position and reject ``[1, 2]``).
    voluptuous-openapi 0.3.0 crashes on this input, so it is asserted directly.
    """
    assert to_openapi(Schema([int, str])) == {
        "type": "array",
        "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
    }


def _arrays_without_items(node: object) -> list[object]:
    """Collect every schema typed ``array`` that has no ``items``."""
    found: list[object] = []
    if isinstance(node, dict):
        if node.get("type") == "array" and "items" not in node:
            found.append(node)
        for key, value in node.items():
            if key not in ("enum", "const", "default", "example"):
                found += _arrays_without_items(value)
    elif isinstance(node, list):
        for item in node:
            found += _arrays_without_items(item)
    return found


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param([], id="empty-list"),
        pytest.param(probatio.Length(min=1), id="length-branch"),
        pytest.param(probatio.ExactSequence([int]), id="exact-sequence"),
        pytest.param(probatio.Contains(1), id="contains"),
        pytest.param(probatio.Unique(), id="unique"),
        pytest.param(probatio.Maybe([]), id="nullable-empty-list"),
        pytest.param(probatio.Any([], str), id="any-branch"),
        pytest.param({"k": [], "n": probatio.Length(max=2)}, id="property"),
        pytest.param(
            probatio.All(
                [str], probatio.All(probatio.Unique()), probatio.Length(min=1)
            ),
            id="nested-all",
        ),
    ],
)
def test_every_array_on_3_0_carries_items(validator: object) -> None:
    """OpenAPI 3.0 requires ``items`` beside ``type: array``."""
    assert _arrays_without_items(to_openapi(Schema(validator))) == []


def test_items_are_only_added_on_3_0() -> None:
    """3.1 is JSON Schema, where an array without ``items`` takes any item."""
    assert to_openapi(Schema([]), openapi_version="3.1.0") == {
        "type": "array",
        "maxItems": 0,
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_metadata_a_serializer_adds_is_left_as_written(version: str) -> None:
    """An ``x-`` extension and a ``discriminator`` hold data, not schemas."""
    metadata = {
        "x-payload": {"type": "array", "nullable": True},
        "discriminator": {"propertyName": "kind", "mapping": {"type": "array"}},
    }

    def hook(node: object) -> object:
        if node is int:
            return {"type": "integer", **metadata}
        return probatio.UNSUPPORTED

    document = to_openapi(
        Schema({"a": int}), custom_serializer=hook, openapi_version=version
    )

    rendered = document["properties"]["a"]
    assert rendered["x-payload"] == metadata["x-payload"]
    assert rendered["discriminator"] == metadata["discriminator"]


@pytest.mark.parametrize(
    "keyword",
    [
        "if",
        "then",
        "else",
        "unevaluatedItems",
        "unevaluatedProperties",
        "contentSchema",
        "additionalItems",
    ],
)
def test_a_serializer_subschema_under_any_keyword_admits_null(keyword: str) -> None:
    """Every keyword that holds a subschema is walked, not just the ones we emit."""

    def hook(node: object) -> object:
        if node is int:
            return {"type": "integer", keyword: {"type": "string", "nullable": True}}
        return probatio.UNSUPPORTED

    document = to_openapi(
        Schema({"a": int}), custom_serializer=hook, openapi_version="3.1.0"
    )

    nested = document["properties"]["a"][keyword]
    assert "nullable" not in nested
    assert "null" in nested["type"]


def test_a_dependent_schema_from_a_serializer_admits_null() -> None:
    """``dependentSchemas`` maps names to schemas, like ``properties``."""

    def hook(node: object) -> object:
        if node is int:
            return {"dependentSchemas": {"b": {"type": "string", "nullable": True}}}
        return probatio.UNSUPPORTED

    document = to_openapi(
        Schema({"a": int}), custom_serializer=hook, openapi_version="3.1.0"
    )

    assert "null" in document["properties"]["a"]["dependentSchemas"]["b"]["type"]


def test_items_are_not_added_to_data() -> None:
    """A default that looks like an array schema is data, and stays as written."""
    looks_like_a_schema = {"type": "array"}
    schema = Schema({probatio.Optional("a", default=looks_like_a_schema): dict})

    document = to_openapi(schema)

    assert document["properties"]["a"]["default"] == {"type": "array"}


def test_empty_array_accepts_only_empty() -> None:
    """An empty list schema accepts only the empty array, not any array."""
    assert to_openapi(Schema([])) == {"type": "array", "items": {}, "maxItems": 0}


def test_default_version_is_3_0() -> None:
    """The default version emits the OpenAPI 3.0 nullable shape, like the oracle."""
    assert to_openapi(Schema(None)) == voluptuous_openapi.convert(
        voluptuous.Schema(None),
    )


def test_custom_serializer_overrides_and_defers() -> None:
    """A custom serializer can override a node or defer with UNSUPPORTED, as oracle."""
    sentinel = object()

    def custom_probatio(node: Any) -> Any:
        return {"type": "custom"} if node is sentinel else UNSUPPORTED

    def custom_voluptuous(node: Any) -> Any:
        if node is sentinel:
            return {"type": "custom"}
        return voluptuous_openapi.UNSUPPORTED

    p = to_openapi(
        Schema({probatio.Optional("a"): sentinel, probatio.Optional("b"): int}),
        custom_serializer=custom_probatio,
    )
    v = voluptuous_openapi.convert(
        voluptuous.Schema(
            {voluptuous.Optional("a"): sentinel, voluptuous.Optional("b"): int},
        ),
        custom_serializer=custom_voluptuous,
    )

    assert canonical_openapi(p) == canonical_openapi(v)


_T = TypeVar("_T")


def _typed_callable(value: int) -> int:
    """A bare callable whose first parameter is annotated, for the oracle test."""
    return value


def _untyped_callable(value):
    """A bare callable with no annotation: renders as the open schema."""
    return value


def _union_callable(value: int | str) -> int | str:
    """A callable annotated with a union: renders as an anyOf, like the oracle."""
    return value


def _typevar_union_callable(value: int | _T) -> Any:  # noqa: UP047
    """A union with a TypeVar member: the TypeVar drops, leaving the bare type."""
    return value


def _optional_typevar_callable(value: _T | None) -> Any:  # noqa: UP047
    """A union of only None and a TypeVar: collapses to the open schema."""
    return value


class _CallableInstance:
    """A callable instance whose __call__ first parameter is annotated."""

    def __call__(self, value: str) -> str:
        """Return the value unchanged."""
        return value


@pytest.mark.parametrize(
    "schema",
    [
        _typed_callable,
        _untyped_callable,
        _union_callable,
        _typevar_union_callable,
        _optional_typevar_callable,
        _CallableInstance(),
        str.strip,
    ],
)
def test_bare_callable_uses_first_param_hint_like_oracle(schema: Any) -> None:
    """A bare callable renders from its first parameter's type hint, matching the oracle."""
    assert to_openapi(Schema(schema)) == voluptuous_openapi.convert(
        voluptuous.Schema(schema),
    )


def _unvalidatable_hint_callable(value: list[collections.abc.Iterable[int]]) -> Any:
    """A container hint the translator refuses: it holds an unchecked Iterable."""
    return value


def _unvalidatable_union_hint_callable(
    value: list[collections.abc.Iterable[int]] | int,
) -> Any:
    """A union with a member the translator refuses."""
    return value


@pytest.mark.parametrize(
    "schema",
    [_unvalidatable_hint_callable, _unvalidatable_union_hint_callable],
    ids=["hint", "union_member"],
)
def test_a_callable_hint_that_cannot_be_validated_opens(schema: Any) -> None:
    """The callable takes the hint as a hint: it opens, and only strict refuses."""
    from probatio.error import SchemaError  # noqa: PLC0415

    assert to_openapi(Schema(schema)) == {}
    with pytest.raises(SchemaError, match="type hint cannot be validated"):
        to_openapi(Schema(schema), strict=True)


def test_bare_callable_with_unresolvable_annotation_is_open_schema() -> None:
    """A callable whose annotation cannot be resolved falls back to {} without leaking."""

    def broken(value: DoesNotExist) -> None:  # type: ignore[name-defined]  # noqa: F821
        return value

    assert to_openapi(Schema(broken)) == {}


@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        (IPv4Address(), {"type": "string", "format": "ipv4"}),
        (IPv6Address(), {"type": "string", "format": "ipv6"}),
        (UUID(), {"type": "string", "format": "uuid"}),
        (Hostname(), {"type": "string", "format": "hostname"}),
        (Fqdn(), {"type": "string", "format": "hostname"}),
        (IPAddress(), {"type": "string"}),
        (Slug(), {"type": "string"}),
        (Time(), {"type": "string", "format": "time"}),
        (Date(), {"type": "string", "format": "date"}),
        (AsDate(), {"type": "string", "format": "date"}),
        (AsTime(), {"type": "string", "format": "time"}),
        (AsDatetime(), {"type": "string", "format": "date-time"}),
        (Port(), {"type": "integer", "minimum": 1, "maximum": 65535}),
        (Percentage(), {"type": "number", "minimum": 0, "maximum": 100}),
        (MultipleOf(5), {"type": "number", "multipleOf": 5}),
        (FromEpoch(), {"type": "number"}),
    ],
)
def test_new_validators_to_openapi(validator: object, expected: dict) -> None:
    """The probatio-only validators render their OpenAPI fragment (no oracle)."""
    assert to_openapi(Schema(validator)) == expected


def test_secret_key_to_openapi_write_only() -> None:
    """A Secret key marks its property writeOnly in the OpenAPI object."""
    schema = Schema({probatio.Required(Secret("password")): str})
    assert to_openapi(schema) == {
        "type": "object",
        "properties": {"password": {"type": "string", "writeOnly": True}},
        "required": ["password"],
        "additionalProperties": False,
    }


def test_secret_layer_description_to_openapi_is_kept() -> None:
    """A description carried on the Secret layer survives into the OpenAPI property."""
    schema = Schema(
        {probatio.Required(Secret("password", description="the token")): str}
    )
    prop = to_openapi(schema)["properties"]["password"]
    assert prop["description"] == "the token"
    assert prop["writeOnly"] is True


def test_date_is_not_exported_as_datetime() -> None:
    """Date (a Datetime subclass) exports format date, not date-time."""
    assert to_openapi(Schema(Date())) == {"type": "string", "format": "date"}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "validator",
    [
        Datetime("%Y"),
        Date("%d/%m/%Y"),
        Time("%H"),
        AsDatetime("%Y"),
        AsDate("%d/%m/%Y"),
        AsTime("%H"),
    ],
)
def test_custom_temporal_format_renders_a_plain_string(
    validator: object, version: str, *, strict: bool
) -> None:
    """A custom strptime format is no ISO form, so it carries no format keyword."""
    document = to_openapi(Schema(validator), openapi_version=version, strict=strict)

    assert document == {"type": "string"}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "json_format"),
    [(Email(), "email"), (Url(), "uri"), (FqdnUrl(), "uri")],
)
def test_called_format_factory_renders_a_formatted_string(
    validator: object, json_format: str, version: str, *, strict: bool
) -> None:
    """Email(), Url() and FqdnUrl() render the string format they are tagged with."""
    document = to_openapi(Schema(validator), openapi_version=version, strict=strict)

    assert document == {"type": "string", "format": json_format}


_NON_EMPTY_BRANCHES = [
    {"type": "string", "minLength": 1},
    {"type": "array", "minItems": 1},
    {"type": "object", "minProperties": 1},
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_non_empty_renders_one_branch_per_sized_type(
    version: str, *, strict: bool
) -> None:
    """NonEmpty alone is a non-empty string, array or object, and nothing else."""
    document = to_openapi(Schema(NonEmpty()), openapi_version=version, strict=strict)

    # OpenAPI 3.0 demands ``items`` on every array, and any item will do here.
    array_items = {"items": {}} if version == "3.0" else {}
    string, array, mapping = _NON_EMPTY_BRANCHES
    assert document == {"anyOf": [string, array | array_items, mapping]}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (All(str, NonEmpty()), {"type": "string", "minLength": 1}),
        (
            All([int], NonEmpty()),
            {"type": "array", "items": {"type": "integer"}, "minItems": 1},
        ),
    ],
)
def test_non_empty_in_all_lands_on_the_typed_sibling(
    schema: object, expected: dict[str, Any], version: str, *, strict: bool
) -> None:
    """Beside a typed sibling, NonEmpty becomes that type's length keyword."""
    document = to_openapi(Schema(schema), openapi_version=version, strict=strict)

    assert document == expected


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("default", "expected"),
    [
        (5, {"default": 5}),
        (None, {"default": None}),
        (list, {"default": []}),
        ({1}, {"default": [1]}),
        ({"nullable": True}, {"default": {"nullable": True}}),
        (float("nan"), {}),
        (object(), {}),
    ],
)
def test_default_to_renders_its_default_when_json_has_one(
    default: object, expected: dict[str, Any], version: str, *, strict: bool
) -> None:
    """DefaultTo carries its default as an annotation, or nothing with no JSON form."""
    document = to_openapi(
        Schema(DefaultTo(default)), openapi_version=version, strict=strict
    )

    assert document == expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("3.0", {"default": {"nullable": True}, "nullable": True}),
        ("3.1.0", {"anyOf": [{"type": "null"}, {"default": {"nullable": True}}]}),
    ],
)
def test_default_to_under_maybe_keeps_its_default_as_written(
    version: str, expected: dict[str, Any]
) -> None:
    """Admitting null leaves a default alone, even one that looks like a schema."""
    schema = Schema(Maybe(DefaultTo({"nullable": True})))

    assert to_openapi(schema, openapi_version=version, strict=True) == expected


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "expected"),
    [
        pytest.param(All(str, DefaultTo(5)), {"type": "string"}, id="after"),
        pytest.param(All(DefaultTo(5), str), {"type": "string"}, id="before"),
        pytest.param(
            All(DefaultTo(5), int), {"default": 5, "type": "integer"}, id="fits"
        ),
        pytest.param(All(int, DefaultTo(5.0)), {"type": "integer"}, id="float"),
    ],
)
def test_an_all_drops_a_default_its_type_turns_away(
    validator: object, expected: dict[str, Any], version: str
) -> None:
    """A merged ``default`` of another JSON type than ``type`` can never apply."""
    document = to_openapi(Schema(validator), openapi_version=version)

    assert document == expected
    _REFERENCE_VALIDATOR[version].check_schema(document)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("3.0", {"type": "string", "nullable": True}),
        ("3.1.0", {"anyOf": [{"type": "null"}, {"type": "string"}]}),
    ],
)
def test_maybe_around_an_all_with_an_unfit_default_drops_it(
    version: str, expected: dict[str, Any]
) -> None:
    """Admitting null afterwards does not bring back a default the type turned away."""
    document = to_openapi(
        Schema(Maybe(All(str, DefaultTo(5)))), openapi_version=version
    )

    assert document == expected
    _REFERENCE_VALIDATOR[version].check_schema(document)


def test_an_all_drops_a_default_its_3_0_schema_turns_away() -> None:
    """The 3.0 document is a valid Schema Object, with no default it rejects."""
    document = to_openapi(Schema(All(str, DefaultTo(5))))

    assert "default" not in document
    OAS30Validator.check_schema(document)
    # 3.0 requires a default to satisfy its schema, and this one never did.
    assert not OAS30Validator(document).is_valid(5)


def test_an_all_keeps_a_null_default_beside_nullable() -> None:
    """On 3.0 ``nullable`` admits a null default beside ``type``."""

    def hook(node: object) -> object:
        """Render ``str`` as a nullable string with a null default."""
        if node is str:
            return {"type": "string", "nullable": True, "default": None}
        return UNSUPPORTED

    rendered = to_openapi(Schema(All(str)), custom_serializer=hook)

    assert rendered == {"type": "string", "nullable": True, "default": None}


def test_new_string_validators_to_openapi() -> None:
    """A character-class validator renders as a string; Base64 adds contentEncoding."""
    assert to_openapi(Schema(Alpha())) == {"type": "string"}
    assert to_openapi(Schema(Base64())) == {
        "type": "string",
        "contentEncoding": "base64",
    }


def test_datetime_enum_stays_serializable() -> None:
    """An In holding a datetime renders ISO strings, not raw datetimes."""
    from datetime import date  # noqa: PLC0415

    from probatio import In  # noqa: PLC0415

    result = to_openapi(Schema(In([date(2020, 1, 1)])))
    assert result == {"type": "string", "enum": ["2020-01-01"]}
    json.dumps(result)


def test_enum_members_render_their_values() -> None:
    """An In holding Enum members renders the member values."""
    from probatio import In  # noqa: PLC0415

    assert to_openapi(Schema(In([Color.RED, Color.BLUE]))) == {
        "type": "string",
        "enum": ["red", "blue"],
    }


def test_unrepresentable_enum_member_widens_to_open() -> None:
    """A member with no JSON form drops the enum to open, not a crash."""
    from probatio import In  # noqa: PLC0415

    assert to_openapi(Schema(In([b"raw"]))) == {}


def test_non_json_default_is_json_safe() -> None:
    """A datetime default renders its ISO string rather than a raw datetime."""
    from datetime import date  # noqa: PLC0415

    from probatio import Optional  # noqa: PLC0415

    schema = Schema({Optional("t", default=date(2020, 1, 1)): object})
    result = to_openapi(schema)
    assert result["properties"]["t"]["default"] == "2020-01-01"
    json.dumps(result)


def test_bytes_match_renders_a_plain_string() -> None:
    """A bytes Match pattern has no OpenAPI form, so it renders a string."""
    import re  # noqa: PLC0415

    from probatio import Match  # noqa: PLC0415

    assert to_openapi(Schema(Match(re.compile(rb"\d+")))) == {"type": "string"}


def test_self_renders_a_recursive_ref() -> None:
    """A Self reference renders a recursive $ref, not a plain string."""
    from probatio import Optional, Self  # noqa: PLC0415

    schema = Schema({"name": str, Optional("children"): [Self]})
    result = to_openapi(schema)
    assert result["properties"]["children"]["items"] == {"$ref": "#"}


def test_cyclic_raw_schema_is_a_clean_error() -> None:
    """A raw dict that references itself is refused, not a bare RecursionError."""
    from probatio.error import SchemaError  # noqa: PLC0415

    node: dict[object, object] = {"v": int}
    node["next"] = node
    with pytest.raises(SchemaError, match="references itself"):
        to_openapi(node)


def test_unrepresentable_default_is_omitted() -> None:
    """A mapping default with no JSON form is dropped rather than emitted raw."""
    from probatio import Optional  # noqa: PLC0415

    schema = Schema({Optional("t", default=b"raw"): object})
    assert "default" not in to_openapi(schema)["properties"]["t"]


def test_exclusive_bounds_use_the_version_form() -> None:
    """3.0 spells an exclusive bound as a boolean flag; 3.1 uses the numeric form."""
    from probatio import All, Range  # noqa: PLC0415

    schema = Schema(All(int, Range(min=0, min_included=False)))
    assert to_openapi(schema, openapi_version="3.0") == {
        "type": "integer",
        "minimum": 0,
        "exclusiveMinimum": True,
    }
    assert to_openapi(schema, openapi_version="3.1.0") == {
        "type": "integer",
        "exclusiveMinimum": 0,
    }


def test_array_length_retargets_to_item_counts() -> None:
    """A Length on an array renders minItems/maxItems, not minLength/maxLength."""
    from probatio import All, Length  # noqa: PLC0415

    assert to_openapi(Schema(All([int], Length(min=1, max=3)))) == {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 1,
        "maxItems": 3,
    }


def test_closed_mapping_forbids_extra_keys() -> None:
    """A strict (PREVENT_EXTRA) mapping renders additionalProperties: false."""
    result = to_openapi(Schema({"a": int}))
    assert result["additionalProperties"] is False


def test_remove_extra_renders_open() -> None:
    """REMOVE_EXTRA accepts extra keys, so it leaves additionalProperties open (absent)."""
    from probatio import REMOVE_EXTRA  # noqa: PLC0415

    result = to_openapi(Schema({"a": int}, extra=REMOVE_EXTRA))
    assert "additionalProperties" not in result


def test_array_length_retargets_min_only() -> None:
    """An array Length with only a minimum retargets to minItems alone."""
    from probatio import All, Length  # noqa: PLC0415

    result = to_openapi(Schema(All([int], Length(min=2))))
    assert result["minItems"] == 2
    assert "maxItems" not in result
    assert "minLength" not in result


def test_array_length_retargets_max_only() -> None:
    """An array Length with only a maximum retargets to maxItems alone."""
    from probatio import All, Length  # noqa: PLC0415

    result = to_openapi(Schema(All([int], Length(max=5))))
    assert result["maxItems"] == 5
    assert "minItems" not in result


def test_msg_renders_its_wrapped_validator() -> None:
    """Msg only swaps the error message, so it renders as the wrapped validator."""
    from probatio import Msg, Range  # noqa: PLC0415

    assert to_openapi(Schema(Msg(Range(min=1), "too small"))) == {
        "type": "number",
        "minimum": 1,
    }


@pytest.mark.parametrize(
    ("some_of", "expected"),
    [
        ((1, 1), {"oneOf": [{"type": "integer"}, {"type": "string"}]}),
        ((1, 2), {"anyOf": [{"type": "integer"}, {"type": "string"}]}),
        ((2, 2), {"allOf": [{"type": "integer"}, {"type": "string"}]}),
        ((0, 1), {}),
    ],
)
def test_some_of_maps_counts_to_combinators(
    some_of: tuple[int, int],
    expected: dict,
) -> None:
    """SomeOf renders oneOf/anyOf/allOf for the counts OpenAPI expresses, else open."""
    from probatio import SomeOf  # noqa: PLC0415

    min_valid, max_valid = some_of
    schema = Schema(
        SomeOf(validators=[int, str], min_valid=min_valid, max_valid=max_valid),
    )
    assert to_openapi(schema) == expected


def test_unique_renders_a_unique_item_array() -> None:
    """Unique renders an array with uniqueItems set, with the items 3.0 demands."""
    from probatio import Unique  # noqa: PLC0415

    assert to_openapi(Schema(Unique()), openapi_version="3.1.0") == {
        "type": "array",
        "uniqueItems": True,
    }
    # OpenAPI 3.0 wants ``items`` beside ``type: array``.
    assert to_openapi(Schema(Unique())) == {
        "type": "array",
        "uniqueItems": True,
        "items": {},
    }


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(probatio.All(probatio.Unique()), id="merged"),
        pytest.param(
            probatio.All(
                [str],
                probatio.All(probatio.Unique()),
                probatio.Length(min=1),
                probatio.Length(min=2),
            ),
            id="allOf-branch",
        ),
    ],
)
def test_a_unique_standing_without_items_gets_them_on_3_0(schema: Any) -> None:
    """Every 3.0 array that ``Unique`` types carries an ``items``, as 3.0 requires."""
    document = to_openapi(Schema(schema))

    arrays = [document, *document.get("allOf", [])]
    unique_arrays = [part for part in arrays if part.get("uniqueItems")]
    assert unique_arrays
    assert all("items" in part for part in unique_arrays)


def test_a_nested_unique_does_not_conflict_with_typed_items_on_3_0() -> None:
    """Inside another ``All`` the items come from a sibling, so no empty one is added."""
    schema = Schema(probatio.All([str], probatio.All(probatio.Unique())))

    assert to_openapi(schema, strict=True) == {
        "type": "array",
        "items": {"type": "string"},
        "uniqueItems": True,
    }


def test_contains_uses_the_keyword_only_on_3_1() -> None:
    """Contains renders the 3.1 ``contains`` keyword; 3.0 drops it to a plain array.

    OpenAPI 3.0 lacks ``contains`` and misreads it, so on 3.0 the constraint widens
    to a bare array rather than emitting a keyword a 3.0 consumer breaks on.
    """
    from probatio import Contains  # noqa: PLC0415

    schema = Schema(Contains(int))
    assert to_openapi(schema, openapi_version="3.1.0") == {
        "type": "array",
        "contains": {"type": "integer"},
    }
    assert to_openapi(schema, openapi_version="3.0") == {"type": "array", "items": {}}


def test_exact_sequence_uses_prefix_items_only_on_3_1() -> None:
    """ExactSequence renders 3.1 prefixItems; on 3.0 only the length it pins survives."""
    from probatio import ExactSequence  # noqa: PLC0415

    schema = Schema(ExactSequence([int, str]))
    assert to_openapi(schema, openapi_version="3.1.0") == {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "items": False,
        "minItems": 2,
        "maxItems": 2,
    }
    assert to_openapi(schema, openapi_version="3.0") == {
        "type": "array",
        "minItems": 2,
        "maxItems": 2,
        "items": {},
    }


def test_an_empty_exact_sequence_loses_nothing_on_3_0() -> None:
    """It pins the empty list, which the length keywords say in full."""
    from probatio import ExactSequence  # noqa: PLC0415

    schema = Schema(ExactSequence([]))

    assert to_openapi(schema, strict=True, openapi_version="3.0") == {
        "type": "array",
        "minItems": 0,
        "maxItems": 0,
        "items": {},
    }


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(Contains(int), id="contains"),
        pytest.param(ExactSequence([int, str]), id="exact_sequence"),
    ],
)
def test_a_keyword_3_0_lacks_is_reported_as_a_loss(validator: object) -> None:
    """Dropping a constraint widens the document, so strict has to say so.

    OpenAPI 3.0 has neither contains nor prefixItems, and misreads them, so they
    cannot be emitted. Handing back the looser array without a word would hide
    that the document now accepts what the schema rejects.
    """
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(validator)

    assert to_openapi(schema, openapi_version="3.0")["type"] == "array"
    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(schema, strict=True, openapi_version="3.0")


def test_duration_renders_a_duration_string() -> None:
    """Duration and AsTimedelta both render a string with the duration format."""
    from probatio import AsTimedelta, Duration  # noqa: PLC0415

    expected = {"type": "string", "format": "duration"}
    assert to_openapi(Schema(Duration())) == expected
    assert to_openapi(Schema(AsTimedelta())) == expected


def test_a_schema_wide_required_policy_reaches_bare_keys() -> None:
    """Under required=True a bare key demands presence, as it does in validation."""
    from probatio import Invalid  # noqa: PLC0415

    schema = Schema({"a": int, "b": str}, required=True)
    with pytest.raises(Invalid):
        schema({"a": 1})
    assert sorted(to_openapi(schema)["required"]) == ["a", "b"]

    # The default policy leaves a bare key optional, and emits no requirement.
    assert "required" not in to_openapi(Schema({"a": int, "b": str}))


def test_the_required_policy_reaches_a_nested_mapping() -> None:
    """A nested plain dict inherits the policy; a nested Schema keeps its own."""
    schema = Schema(
        {"a": int, "nested": {"b": int}, "own": Schema({"c": int}, required=False)},
        required=True,
    )
    result = to_openapi(schema)

    assert result["properties"]["nested"]["required"] == ["b"]
    assert "required" not in result["properties"]["own"]


def test_a_bare_or_custom_marker_follows_the_policy_like_the_engine() -> None:
    """The engine requires any marker that does not opt out, so the codec must too."""
    from probatio import Invalid  # noqa: PLC0415
    from probatio.markers import Marker  # noqa: PLC0415

    class Tagged(Marker):
        """A user-defined marker that adds nothing to presence semantics."""

    for key in (Marker("a"), Tagged("a")):
        schema = Schema({key: int, "z": int}, required=True)
        with pytest.raises(Invalid):
            schema({"z": 1})
        assert "a" in to_openapi(schema)["required"], type(key).__name__


def test_a_shape_key_never_enters_required() -> None:
    """A key matching by shape has no name to demand, so it widens, reported by strict."""
    from probatio import Optional  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({str: int, Optional("label"): str}, required=True)
    result = to_openapi(schema)

    # The mapping accepts {"x": 1}; a document demanding "<class 'str'>" would not.
    assert schema({"x": 1}) == {"x": 1}
    assert "required" not in result
    assert "<class" not in str(result)
    with pytest.raises(SchemaError, match="matched by shape"):
        to_openapi(schema, strict=True)


def test_extra_never_demands_presence_under_the_policy() -> None:
    """Extra is the catch-all; the engine compiles it optional whatever the policy."""
    from probatio import Extra  # noqa: PLC0415

    schema = Schema({Extra: int}, required=True)
    assert schema({}) == {}
    result = to_openapi(schema, strict=True)  # nothing to report: nothing is lost
    assert "required" not in result
    assert result["additionalProperties"] == {"type": "integer"}


def test_a_wrapped_extra_follows_ordinary_marker_rules() -> None:
    """Only the raw Extra spelling is the catch-all; Required(Extra) demands a key."""
    from probatio import Extra, Invalid, Required  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({Required(Extra): int})
    with pytest.raises(Invalid):
        schema({})
    # No keyword can demand "some key exists", so the document widens, and strict
    # must say so rather than treat it as the catch-all.
    with pytest.raises(SchemaError, match="matched by shape"):
        to_openapi(schema, strict=True)


def test_a_bare_any_key_under_the_policy_demands_one_of_its_names() -> None:
    """A bare Any key is a bare key, so required=True demands one of its names."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Invalid  # noqa: PLC0415

    schema = Schema({AnyKey("a", "b"): int}, required=True)
    with pytest.raises(Invalid):
        schema({})
    assert to_openapi(schema)["anyOf"] == [{"required": ["a"]}, {"required": ["b"]}]


def test_the_required_policy_reaches_a_mapping_inside_a_list() -> None:
    """The policy travels through a sequence to the dict it holds, as validation does."""
    from probatio import Invalid  # noqa: PLC0415

    schema = Schema({"a": [{"b": int}]}, required=True)
    with pytest.raises(Invalid):
        schema({"a": [{}]})
    assert to_openapi(schema)["properties"]["a"]["items"]["required"] == ["b"]


def test_only_a_bare_or_required_key_follows_the_policy() -> None:
    """Every other marker accepts absence under required=True, as the engine does."""
    from probatio import (  # noqa: PLC0415
        Alias,
        Exclusive,
        Forbidden,
        Inclusive,
        Invalid,
        Optional,
        Remove,
        Required,
    )

    markers = {
        "Optional": Optional("a"),
        "Remove": Remove("a"),
        "Forbidden": Forbidden("a"),
        "Inclusive": Inclusive("a", "g"),
        "Exclusive": Exclusive("a", "g"),
        "Alias": Alias("a", "b"),
        "Required with default": Required("a", default=1),
    }
    for label, marker in markers.items():
        schema = Schema({marker: int, "z": int}, required=True)
        # The engine accepts the key's absence, so the document must too.
        assert schema({"z": 1}) is not None, label
        assert "a" not in to_openapi(schema).get("required", []), label

    with pytest.raises(Invalid):
        Schema({Required("a"): int, "z": int}, required=True)({"z": 1})


def test_a_required_default_does_not_demand_presence() -> None:
    """A default fills the key in, so the document must not reject its absence."""
    from probatio import Required  # noqa: PLC0415

    schema = Schema({Required("a", default=1): int})
    result = to_openapi(schema)

    assert schema({}) == {"a": 1}
    assert "required" not in result


def test_a_required_any_key_with_a_default_demands_no_name() -> None:
    """The same for an Any key: the default satisfies it, so no name is demanded."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Required  # noqa: PLC0415

    result = to_openapi(Schema({Required(AnyKey("a", "b"), default=1): int}))

    assert "anyOf" not in result
    assert sorted(result["properties"]) == ["a", "b"]


def test_a_declining_default_is_reported_not_encoded() -> None:
    """What a factory returns is sampled, so the document never depends on it."""
    from probatio import UNDEFINED, Invalid, Required  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({Required("a", default=lambda: UNDEFINED): int})
    with pytest.raises(Invalid):
        schema({})

    # The document accepts the absence, which is a widening and therefore safe.
    assert "required" not in to_openapi(schema)
    with pytest.raises(SchemaError, match="decline"):
        to_openapi(schema, strict=True)


def test_a_declining_default_on_an_optional_key_reports_nothing() -> None:
    """An optional key's absence never fails, so a decline there loses nothing."""
    from probatio import UNDEFINED, Optional  # noqa: PLC0415

    schema = Schema({Optional("a", default=lambda: UNDEFINED): int})
    assert schema({}) == {}
    # Lossless both ways, so strict has nothing to report.
    assert "required" not in to_openapi(schema, strict=True)


def test_a_stateful_default_factory_never_narrows() -> None:
    """A factory that declines once and yields next must not demand the key."""
    from probatio import UNDEFINED, Required  # noqa: PLC0415

    state = {"calls": 0}

    def flaky() -> object:
        """Decline the first time it is asked, then supply a value."""
        state["calls"] += 1
        return UNDEFINED if state["calls"] == 1 else 7

    schema = Schema({Required("a", default=flaky): int})
    # Conversion samples the decline; validation then fills the key in.
    document = to_openapi(schema)
    assert schema({}) == {"a": 7}
    assert jsonschema.Draft202012Validator(document).is_valid({})


def test_a_default_factory_is_asked_once() -> None:
    """The factory is user code, so a conversion calls it exactly once per key."""
    from probatio import Required  # noqa: PLC0415

    calls = []

    def once() -> int:
        """Return a default, recording that it was asked."""
        calls.append(1)
        return 1

    to_openapi(Schema({Required("a", default=once): int}))
    assert len(calls) == 1


def test_a_required_key_without_a_default_still_demands_presence() -> None:
    """Only a default lifts the requirement; without one it stands."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Required  # noqa: PLC0415

    assert to_openapi(Schema({Required("a"): int}))["required"] == ["a"]
    assert to_openapi(Schema({Required(AnyKey("a", "b")): int}))["anyOf"] == [
        {"required": ["a"]},
        {"required": ["b"]},
    ]


@pytest.mark.parametrize("version", ["3.1", "3", "3.0.0", "banana", ""])
def test_an_unrecognised_openapi_version_is_refused(version: str) -> None:
    """A version matching neither spelling would render a document that is neither."""
    with pytest.raises(ValueError, match="unknown openapi_version") as caught:
        to_openapi(Schema({"x": str}), openapi_version=version)
    # The message names what is accepted, and the one misspelling people reach for.
    assert "'3.0'" in str(caught.value)
    assert "'3.1.0'" in str(caught.value)


def test_the_two_accepted_versions_still_render() -> None:
    """The exact spellings the oracle's enum uses keep working, and differ."""
    from probatio import Maybe  # noqa: PLC0415

    schema = Schema({"x": Maybe(str)})
    on_30 = to_openapi(schema, openapi_version="3.0")["properties"]["x"]
    on_31 = to_openapi(schema, openapi_version="3.1.0")["properties"]["x"]

    assert on_30 == {"type": "string", "nullable": True}
    assert on_31 == {"anyOf": [{"type": "null"}, {"type": "string"}]}


def test_inclusive_group_renders_all_or_none_per_version() -> None:
    """An Inclusive group renders dependentRequired on 3.1 and a oneOf form on 3.0.

    OpenAPI 3.0 lacks dependentRequired (and silently ignores it), so all-or-none
    is spelled with keywords 3.0 has: every member present, or none present.
    """
    from probatio import Inclusive  # noqa: PLC0415

    schema = Schema({Inclusive("a", "g"): int, Inclusive("b", "g"): int})
    assert to_openapi(schema, openapi_version="3.1.0")["dependentRequired"] == {
        "a": ["b"],
        "b": ["a"],
    }
    assert to_openapi(schema, openapi_version="3.0")["allOf"] == [
        {
            "oneOf": [
                {"required": ["a", "b"]},
                {"not": {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]}},
            ],
        },
    ]


def test_key_presence_rules_reach_the_document() -> None:
    """A rule beside the mapping is rendered, not dropped.

    Losing one leaves a document that tells a consumer, an LLM reading a tool
    schema among them, that a combination is valid which the schema rejects.
    """
    from probatio import AtLeastOne, AtMostOne, ExactlyOne  # noqa: PLC0415

    base = Schema({probatio.Optional("a"): str, probatio.Optional("b"): str})

    at_least = to_openapi(Schema(probatio.All(AtLeastOne("a", "b"), base)))
    assert at_least["anyOf"] == [{"required": ["a"]}, {"required": ["b"]}]

    exactly = to_openapi(Schema(probatio.All(ExactlyOne("a", "b"), base)))
    assert exactly["oneOf"] == [{"required": ["a"]}, {"required": ["b"]}]

    at_most = to_openapi(Schema(probatio.All(AtMostOne("a", "b"), base)))
    assert at_most["not"] == {"anyOf": [{"required": ["a", "b"]}]}


class _Unhashable:
    """A validator-shaped object with equality and no hash, as a selector is."""

    def __eq__(self, other: object) -> bool:
        return self is other

    __hash__ = None  # type: ignore[assignment]

    def __call__(self, value: object) -> object:
        return value


def test_an_unhashable_node_is_simply_not_one_of_the_known_ones() -> None:
    """Asking whether a node is a known one must not hash what cannot be hashed.

    Home Assistant's selectors all define equality without a hash, and a third
    of its config flow schemas hold one, so this is the difference between a
    document and a TypeError.
    """
    rendered = to_openapi(Schema({probatio.Required("a"): _Unhashable()}))

    assert rendered["properties"]["a"] == {}


def test_a_leading_ensure_list_offers_what_it_wraps_per_version() -> None:
    """EnsureList takes a scalar or None, and each version spells null its own way."""
    from probatio import EnsureList  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(probatio.All(EnsureList(), [int]))

    assert to_openapi(schema, openapi_version="3.1.0") == {
        "anyOf": [
            {"type": "integer"},
            {"type": "null"},
            {"type": "array", "items": {"type": "integer"}},
        ],
    }
    # 3.0 has no null type, so null rides along as the flag it is there. Beside
    # other branches that flag becomes a nullable object, which lets every
    # object through as well, so the document is wider than the schema.
    assert to_openapi(schema, openapi_version="3.0") == {
        "anyOf": [
            {"type": "integer"},
            {"type": "array", "items": {"type": "integer"}},
            {"type": "object", "nullable": True, "description": "Must be null"},
        ],
    }
    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(schema, strict=True, openapi_version="3.0")


def test_a_scalar_branch_3_0_cannot_narrow_is_offered_anyway() -> None:
    """Taking one value too many beats saying nothing at all.

    With no named type the null half cannot be dropped, and 3.0 cannot rule null
    out. The branch still goes in, keeping the array exclusion 3.0 can spell:
    wider than the schema is the direction the contract allows, where leaving it
    out would reject input the schema accepts. Strict refuses the imprecision.

    The length bound is what makes this test about that imprecision. Without it
    the empty list is allowed, the null form rides along, and its own report
    would satisfy the strict assertion whatever the scalar branch did.
    """
    from probatio import UNSUPPORTED, EnsureList  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    inner = [int]

    def hook(node: object) -> object:
        if node is not inner:
            return UNSUPPORTED
        return {"type": "array", "items": {"nullable": True}, "minItems": 1}

    schema = Schema(probatio.All(EnsureList(), inner))

    rendered = to_openapi(schema, openapi_version="3.0", custom_serializer=hook)
    assert rendered["anyOf"][0] == {
        "allOf": [{"nullable": True}, {"not": {"type": "array", "items": {}}}],
    }
    with pytest.raises(SchemaError, match="wider than the schema"):
        to_openapi(schema, strict=True, openapi_version="3.0", custom_serializer=hook)


def test_a_list_with_no_scalar_form_carries_null_on_the_array() -> None:
    """Nothing stands beside the array, so a bare nullable flag says the rest."""
    from probatio import EnsureList  # noqa: PLC0415

    schema = Schema(probatio.All(EnsureList(), [[int]]))

    # Alone on the array the flag is exact, an array or null and nothing else,
    # so strict has nothing to report.
    assert to_openapi(schema, strict=True, openapi_version="3.0") == {
        "type": "array",
        "items": {"type": "array", "items": {"type": "integer"}},
        "nullable": True,
    }


def test_a_nullable_item_gives_its_non_null_half_as_the_scalar() -> None:
    """OpenAPI 3.0 writes null as a flag on a named type, so dropping it says the rest.

    The lone value is never the null half, since None becomes the empty list
    rather than a list holding it.
    """
    from probatio import EnsureList, Length, Maybe  # noqa: PLC0415

    schema = Schema(probatio.All(EnsureList(), [Maybe(int)], Length(min=1)))

    assert to_openapi(schema, openapi_version="3.0") == {
        "anyOf": [
            {"type": "integer"},
            {
                "type": "array",
                "items": {"type": "integer", "nullable": True},
                "minItems": 1,
            },
        ],
    }


def test_a_leading_ensure_list_over_a_sequence_is_a_loss() -> None:
    """Positional items are a shape the branches cannot be read off, so strict says so."""
    from probatio import EnsureList, ExactSequence  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(probatio.All(EnsureList(), ExactSequence([int])))

    # 3.1 is the version that spells prefixItems; 3.0 drops it well before this.
    assert "anyOf" not in to_openapi(schema, openapi_version="3.1.0")
    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(schema, strict=True, openapi_version="3.1.0")


def test_a_custom_serializer_still_owns_a_leading_ensure_list() -> None:
    """An override for that node is the caller's answer, not the built-in branches."""
    from probatio import UNSUPPORTED, EnsureList  # noqa: PLC0415

    claimed = EnsureList()

    def hook(node: object) -> object:
        return {"type": "string"} if node is claimed else UNSUPPORTED

    rendered = to_openapi(Schema(probatio.All(claimed, [int])), custom_serializer=hook)

    assert "anyOf" not in rendered


def test_a_trailing_ensure_list_describes_the_unwrapped_value() -> None:
    """The members before it judge the value unwrapped, so only that form is offered."""
    from probatio import EnsureList  # noqa: PLC0415

    assert to_openapi(Schema(probatio.All(int, EnsureList()))) == {"type": "integer"}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "later",
    ["item", "bare", "nested", "nested_later", "removing"],
)
def test_the_parts_after_a_reshaped_list_are_left_out(later: str, version: str) -> None:
    """Parts after one that makes or thins out a list see that list, so they widen."""
    from probatio import EnsureList, Length, Remove  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    node, value, result = {
        "item": (probatio.All(int, EnsureList(int), Length(min=1)), 1, [1]),
        "bare": (probatio.All(int, EnsureList(), Length(min=1)), 1, [1]),
        "nested": (
            probatio.All(int, probatio.All(EnsureList(), [int]), Length(min=1)),
            1,
            [1],
        ),
        "nested_later": (
            probatio.All(probatio.All(int, EnsureList(int)), Length(min=1)),
            1,
            [1],
        ),
        "removing": (probatio.All(EnsureList(Remove(int)), Length(max=0)), [1], []),
    }[later]
    schema = Schema(node)
    validator = OAS30Validator if version == "3.0" else OAS31Validator

    assert schema(value) == result
    validator(to_openapi(schema, openapi_version=version)).validate(value)
    with pytest.raises(SchemaError, match="one that makes or thins out a list"):
        to_openapi(schema, strict=True, openapi_version=version)


def _render_or_refuse(schema: Schema, **options: Any) -> object:
    """Render a schema, or name the error the codec raised instead."""
    from probatio.error import SchemaError  # noqa: PLC0415

    try:
        return to_openapi(schema, **options)
    except SchemaError as exc:
        return f"SchemaError: {exc}"


def _unknown_item(value):
    """Pass anything, as a callable with no hint for the codec to read."""
    return value


def _ensure_list_twins() -> dict[str, tuple[Schema, Schema]]:
    """Pair each ``EnsureList(item)`` with the ``All(EnsureList(), [item])`` it stands for."""
    from probatio import ALLOW_EXTRA, REMOVE_EXTRA, EnsureList, Length, Unique  # noqa: PLC0415
    from probatio import Optional as OptionalKey  # noqa: PLC0415

    mapping = {"a": int, OptionalKey("b"): str}
    return {
        "type": (
            Schema(EnsureList(int)),
            Schema(probatio.All(EnsureList(), [int])),
        ),
        "mapping": (
            Schema(EnsureList(mapping)),
            Schema(probatio.All(EnsureList(), [mapping])),
        ),
        "nullable_item": (
            Schema(EnsureList(Maybe(int))),
            Schema(probatio.All(EnsureList(), [Maybe(int)])),
        ),
        "list_item": (
            Schema(EnsureList([int])),
            Schema(probatio.All(EnsureList(), [[int]])),
        ),
        "open_item": (
            Schema(EnsureList(_unknown_item)),
            Schema(probatio.All(EnsureList(), [_unknown_item])),
        ),
        "at_the_head": (
            Schema(probatio.All(EnsureList(int), Length(min=1), Unique())),
            Schema(probatio.All(EnsureList(), [int], Length(min=1), Unique())),
        ),
        "dropping_keys_at_the_head": (
            Schema(
                probatio.All(EnsureList({"a": int}), Length(min=1)),
                extra=REMOVE_EXTRA,
            ),
            Schema(
                probatio.All(EnsureList(), [{"a": int}], Length(min=1)),
                extra=REMOVE_EXTRA,
            ),
        ),
        "in_an_open_mapping": (
            Schema({"x": EnsureList({"a": int})}, extra=ALLOW_EXTRA),
            Schema({"x": probatio.All(EnsureList(), [{"a": int}])}, extra=ALLOW_EXTRA),
        ),
    }


@pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("name", list(_ensure_list_twins()))
def test_ensure_list_with_an_item_renders_as_its_all_twin(
    name: str, version: str, *, strict: bool
) -> None:
    """EnsureList(item) renders, and refuses, exactly as All(EnsureList(), [item])."""
    item_form, all_form = _ensure_list_twins()[name]

    assert _render_or_refuse(
        item_form, openapi_version=version, strict=strict
    ) == _render_or_refuse(all_form, openapi_version=version, strict=strict)


def test_ensure_list_with_an_item_offers_what_it_wraps_per_version() -> None:
    """EnsureList(item) offers the item, a list, and null, each version its own way."""
    from probatio import EnsureList  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(EnsureList(int))

    assert to_openapi(schema, openapi_version="3.1.0", strict=True) == {
        "anyOf": [
            {"type": "integer"},
            {"type": "null"},
            {"type": "array", "items": {"type": "integer"}},
        ],
    }
    assert to_openapi(schema, openapi_version="3.0") == {
        "anyOf": [
            {"type": "integer"},
            {"type": "array", "items": {"type": "integer"}},
            {"type": "object", "nullable": True, "description": "Must be null"},
        ],
    }
    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(schema, strict=True, openapi_version="3.0")


def test_ensure_list_with_an_open_item_is_refused_by_strict() -> None:
    """An item with no exact rendering widens, and strict says so on both versions."""
    from probatio import EnsureList  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(EnsureList(_unknown_item))

    for version in ("3.0", "3.1.0"):
        with pytest.raises(SchemaError, match="cannot represent"):
            to_openapi(schema, strict=True, openapi_version=version)


def test_a_custom_serializer_owns_an_ensure_list_with_an_item() -> None:
    """An override for the node is the caller's answer, and it is asked once."""
    from probatio import EnsureList  # noqa: PLC0415

    claimed = EnsureList(int)
    seen: list[object] = []

    def hook(node: object) -> object:
        seen.append(node)
        return {"type": "string"} if node is claimed else UNSUPPORTED

    assert to_openapi(Schema(claimed), custom_serializer=hook) == {"type": "string"}
    assert sum(1 for node in seen if node is claimed) == 1


def test_ensure_list_with_an_item_scopes_self_to_the_item() -> None:
    """A Self in the item refers to the item, so the item becomes the component."""
    from probatio import EnsureList, Self  # noqa: PLC0415
    from probatio import Optional as OptionalKey  # noqa: PLC0415

    schema = Schema(EnsureList({"name": str, OptionalKey("children"): [Self]}))
    node = {"$ref": "#/components/schemas/schema1"}
    components: dict[str, Any] = {}

    assert to_openapi(schema, openapi_version="3.1.0", components=components) == {
        "anyOf": [
            {"allOf": [node, {"not": {"type": "array"}}, {"not": {"type": "null"}}]},
            {"type": "null"},
            {"type": "array", "items": node},
        ],
    }
    assert components["schemas"] == {
        "schema1": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "children": {"type": "array", "items": node},
            },
            "additionalProperties": False,
        },
    }


def test_conditional_required_rules_reach_the_document() -> None:
    """A rule that makes one key depend on another is rendered, not dropped."""
    from probatio import RequiredIf, RequiredWithout  # noqa: PLC0415

    base = Schema({probatio.Optional(name): str for name in ("a", "b")})

    without = to_openapi(Schema(probatio.All(RequiredWithout("a", "b"), base)))
    assert without["anyOf"] == [{"required": ["a"]}, {"required": ["b"]}]

    conditional = Schema(probatio.All(RequiredIf({"a": "x"}, "b"), base))
    # OpenAPI 3.0 has no const, so equality is a one-member enum there.
    assert to_openapi(conditional, openapi_version="3.0")["anyOf"] == [
        {"not": {"properties": {"a": {"enum": ["x"]}}, "required": ["a"]}},
        {"required": ["b"]},
    ]
    assert to_openapi(conditional, openapi_version="3.1.0")["anyOf"] == [
        {"not": {"properties": {"a": {"const": "x"}}, "required": ["a"]}},
        {"required": ["b"]},
    ]


def test_required_with_renders_per_version() -> None:
    """RequiredWith is dependentRequired on 3.1 and an implication on 3.0."""
    from probatio import RequiredWith  # noqa: PLC0415

    base = Schema({probatio.Optional(name): str for name in ("a", "b")})
    schema = Schema(probatio.All(RequiredWith("a", "b"), base))

    assert to_openapi(schema, openapi_version="3.1.0")["dependentRequired"] == {
        "a": ["b"],
    }
    assert to_openapi(schema, openapi_version="3.0")["anyOf"] == [
        {"not": {"anyOf": [{"required": ["a"]}]}},
        {"required": ["b"]},
    ]


def test_all_or_none_rule_renders_per_version() -> None:
    """AllOrNone uses dependentRequired on 3.1 and spells it out on 3.0."""
    from probatio import AllOrNone  # noqa: PLC0415

    schema = Schema(
        probatio.All(
            AllOrNone("a", "b"),
            Schema({probatio.Optional("a"): str, probatio.Optional("b"): str}),
        ),
    )

    assert to_openapi(schema, openapi_version="3.1.0")["dependentRequired"] == {
        "a": ["b"],
        "b": ["a"],
    }
    assert to_openapi(schema, openapi_version="3.0")["allOf"] == [
        {"anyOf": [{"not": {"required": ["a"]}}, {"required": ["b"]}]},
        {"anyOf": [{"not": {"required": ["b"]}}, {"required": ["a"]}]},
    ]


def test_group_keyed_on_an_any_keeps_its_constraint_per_version() -> None:
    """A group member can be an Any over names, and the constraint still renders.

    The member is one member whichever of its names shows up, so 3.1 falls back to
    allOf (dependentRequired cannot say "at least one of those") while 3.0 keeps
    the oneOf form it already used, widened to match on member presence.
    """
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Inclusive  # noqa: PLC0415

    schema = Schema({Inclusive(AnyKey("a", "b"), "g"): int, Inclusive("c", "g"): int})
    either = {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]}

    on_31 = to_openapi(schema, openapi_version="3.1.0")
    assert "dependentRequired" not in on_31
    assert on_31["allOf"] == [
        {"anyOf": [{"not": either}, {"required": ["c"]}]},
        {"anyOf": [{"not": {"required": ["c"]}}, either]},
    ]

    assert to_openapi(schema, openapi_version="3.0")["allOf"] == [
        {
            "oneOf": [
                {"allOf": [either, {"required": ["c"]}]},
                {"not": {"anyOf": [either, {"required": ["c"]}]}},
            ],
        },
    ]


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_name_another_key_takes_first_gets_an_open_property(version: str) -> None:
    """An ``Any`` key's value schema is not imposed on a name a ``Remove`` takes first."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Optional, Remove  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({Optional(AnyKey("a", "b")): int, Remove(str): str})
    assert schema({"a": "dropped"}) == {}

    document = to_openapi(schema, openapi_version=version)
    assert document["properties"] == {"a": {}, "b": {}}
    with pytest.raises(SchemaError, match="another key is tried for first"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_removed_key_passes_on_what_its_value_rejects(version: str) -> None:
    """The property of a Remove says what the key is passed on to as well."""
    from probatio import ALLOW_EXTRA, Remove  # noqa: PLC0415

    def properties(schema: Schema) -> Any:
        return to_openapi(schema, openapi_version=version, strict=True)["properties"]

    # Nothing to pass on to: a value the Remove rejects is an error.
    assert properties(Schema({Remove("old"): int})) == {"old": {"type": "integer"}}
    # An open policy keeps the key with any value.
    assert properties(Schema({Remove("old"): int}, extra=ALLOW_EXTRA)) == {"old": {}}
    # A variable key takes what the Remove does not.
    assert properties(Schema({Remove("old"): int, str: str})) == {
        "old": {"anyOf": [{"type": "integer"}, {"type": "string"}]}
    }


def test_a_remove_of_names_passes_each_of_them_on() -> None:
    """A Remove around an Any of names is finished the same way, name by name."""
    from probatio import ALLOW_EXTRA, Remove  # noqa: PLC0415
    from probatio import Any as AnyKey  # noqa: PLC0415

    schema = Schema({"a": str, Remove(AnyKey("a", "b")): int}, extra=ALLOW_EXTRA)
    assert to_openapi(schema)["properties"] == {"a": {"type": "string"}, "b": {}}


def test_a_removed_key_an_any_key_also_lists_is_open() -> None:
    """The Any key is one of the keys the Remove passes on to, and takes other values."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Optional, Remove  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({Optional(AnyKey("a", "b")): int, Remove("b"): str})
    assert to_openapi(schema)["properties"]["b"] == {}
    with pytest.raises(SchemaError, match="a removed key another Any key also lists"):
        to_openapi(schema, strict=True)


def test_a_remove_of_a_type_does_not_close_an_open_mapping() -> None:
    """Remove(str) matches every name and still rejects nothing under ALLOW_EXTRA."""
    from probatio import ALLOW_EXTRA, Remove  # noqa: PLC0415

    schema = Schema({Remove(str): int}, extra=ALLOW_EXTRA)
    assert to_openapi(schema, strict=True)["additionalProperties"] is True


def test_a_removed_key_keeps_what_it_says_about_itself() -> None:
    """Widening the values a property takes leaves its description and secret flag."""
    from probatio import ALLOW_EXTRA, Remove, Secret  # noqa: PLC0415

    described = Secret(Remove("old", description="legacy field"))
    assert to_openapi(Schema({described: int}, extra=ALLOW_EXTRA))["properties"] == {
        "old": {"description": "legacy field", "writeOnly": True}
    }
    assert to_openapi(Schema({described: int, str: str}))["properties"] == {
        "old": {
            "description": "legacy field",
            "writeOnly": True,
            "anyOf": [{"type": "integer"}, {"type": "string"}],
        }
    }


def test_a_removed_key_beside_a_key_that_cannot_take_it_reports_the_widening() -> None:
    """An open value hides the union, and the widening is reported all the same."""
    from probatio import Remove, SomeOf  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    removing = {Remove("old"): int, int: object, str: float}
    assert to_openapi(Schema(removing))["properties"] == {"old": {}}
    # The open value also merges without its key (``{"x": "s"}`` passes the
    # document, not the mapping), so either report may come first.
    with pytest.raises(
        SchemaError,
        match=r"a variable key that may not take it|hold for different names",
    ):
        to_openapi(Schema(removing), strict=True)

    exactly_one = Schema(SomeOf([removing, {"old": str}], min_valid=1, max_valid=1))
    assert exactly_one({"old": "text"}) == {"old": "text"}
    assert "oneOf" not in to_openapi(exactly_one)


def test_a_remove_keeps_a_property_of_its_own_under_a_shared_serializer() -> None:
    """A later key of the same name is told apart even when both render one dict."""
    from probatio import ALLOW_EXTRA, Optional, Remove  # noqa: PLC0415

    shared = {"type": "integer"}
    schema = Schema({Remove("a"): int, Optional("a"): int}, extra=ALLOW_EXTRA)

    document = to_openapi(
        schema, custom_serializer=lambda node: shared if node is int else UNSUPPORTED
    )
    assert document["properties"] == {"a": {"type": "integer"}}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_removed_key_keeps_the_object_constraint_it_is_passed_on_to(
    version: str,
) -> None:
    """An "any object" value folds to an open object, and not to an open property."""
    from probatio import Remove, SomeOf  # noqa: PLC0415

    removing = {Remove("old"): int, str: dict}
    document = to_openapi(Schema(removing), openapi_version=version, strict=True)
    assert document["additionalProperties"] is True
    assert document["properties"] == {
        "old": {
            "anyOf": [
                {"type": "integer"},
                {"type": "object", "additionalProperties": True},
            ]
        }
    }

    # Several value schemas stay a union of what each of them rendered as.
    both = to_openapi(
        Schema({Remove("old"): int, Remove(str): float, str: dict}),
        openapi_version=version,
    )
    assert both["properties"]["old"]["anyOf"][1] == {
        "anyOf": [{"type": "number"}, {"type": "object", "additionalProperties": True}]
    }

    # The property rejects a string, so exactly one branch takes one.
    exactly_one = Schema(SomeOf([removing, {"old": str}], min_valid=1, max_valid=1))
    assert exactly_one({"old": "text"}) == {"old": "text"}
    choice = to_openapi(exactly_one, openapi_version=version)
    assert jsonschema.Draft202012Validator(choice).is_valid({"old": "text"})


def test_removes_alone_before_an_open_policy_widen_nothing() -> None:
    """A second Remove of the name passes on too, and the policy keeps the rest."""
    from probatio import ALLOW_EXTRA, Remove  # noqa: PLC0415
    from probatio import Any as AnyKey  # noqa: PLC0415

    schema = Schema(
        {Remove("a"): int, Remove(AnyKey("a", "b")): str}, extra=ALLOW_EXTRA
    )
    assert to_openapi(schema, strict=True)["properties"] == {"a": {}, "b": {}}


def test_a_literal_key_keeps_its_property_beside_an_any_key() -> None:
    """A literal key is found before an Any key is tried, also when it is written first."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Optional  # noqa: PLC0415

    schema = Schema({"a": int, Optional(AnyKey("a", "b")): str})
    assert schema({"a": 1}) == {"a": 1}
    assert to_openapi(schema)["properties"] == {
        "a": {"type": "integer"},
        "b": {"type": "string"},
    }


def test_a_contested_name_writes_no_constraint() -> None:
    """A name another key can also match carries no presence or group rule."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Inclusive, Required  # noqa: PLC0415

    at_least_one = to_openapi(Schema({Required(AnyKey("a", "b")): int, "a": int}))
    assert "anyOf" not in at_least_one
    assert sorted(at_least_one["properties"]) == ["a", "b"]

    grouped = to_openapi(
        Schema(
            {
                Inclusive(AnyKey("a", "b"), "g"): int,
                "a": int,
                Inclusive("c", "g"): int,
            }
        ),
        openapi_version="3.1.0",
    )
    assert "allOf" not in grouped
    assert "dependentRequired" not in grouped


def test_a_variable_key_contests_every_name_an_any_lists() -> None:
    """A key matching by shape can take any name, so no presence rule is written."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Inclusive  # noqa: PLC0415

    result = to_openapi(
        Schema(
            {
                str: int,
                Inclusive(AnyKey("a", "b"), "g"): int,
                Inclusive("c", "g"): int,
            }
        ),
        openapi_version="3.1.0",
    )

    assert "allOf" not in result
    assert "dependentRequired" not in result


def test_a_group_losing_a_member_renders_nothing() -> None:
    """A group is all its members or none, so one it cannot write drops the rule."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Exclusive, Inclusive  # noqa: PLC0415

    # Rendering only the remaining members would demand one of them, rejecting
    # input the mapping accepts through the member that could not be written.
    required_exclusive = to_openapi(
        Schema(
            {
                Exclusive(AnyKey("a", "b"), "g"): int,
                "a": int,
                Exclusive("c", "g", required=True): int,
            }
        )
    )
    assert "allOf" not in required_exclusive

    grouped = to_openapi(
        Schema(
            {
                Inclusive(AnyKey("a", "b"), "g"): int,
                "a": int,
                Inclusive("c", "g"): int,
                Inclusive("d", "g"): int,
            }
        ),
        openapi_version="3.1.0",
    )
    assert "allOf" not in grouped
    assert "dependentRequired" not in grouped


def test_a_variable_key_as_a_group_member_renders_no_rule() -> None:
    """A member matching by shape has no names for an object-level rule."""
    from probatio import Inclusive  # noqa: PLC0415

    result = to_openapi(
        Schema({Inclusive(str, "g"): int, Inclusive("c", "g"): int}),
        openapi_version="3.1.0",
    )

    assert "allOf" not in result
    assert "dependentRequired" not in result


def test_strict_refuses_to_drop_a_contested_rule() -> None:
    """Dropping the rule widens the document, which strict mode exists to refuse."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Inclusive, Required  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    required = Schema({Required(AnyKey("a", "b")): int, "a": int})
    with pytest.raises(SchemaError, match="another key can also match"):
        to_openapi(required, strict=True)

    grouped = Schema(
        {Inclusive(AnyKey("a", "b"), "g"): int, "a": int, Inclusive("c", "g"): int}
    )
    with pytest.raises(SchemaError, match="another key can also match"):
        to_openapi(grouped, strict=True)


def test_exclusive_group_keyed_on_an_any_renders_at_most_one() -> None:
    """An Exclusive group keyed on an Any excludes the other members on both versions."""
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Exclusive  # noqa: PLC0415

    schema = Schema({Exclusive(AnyKey("a", "b"), "e"): int, Exclusive("c", "e"): int})
    either = {"anyOf": [{"required": ["a"]}, {"required": ["b"]}]}
    at_most_one = [
        {"not": {"anyOf": [{"allOf": [either, {"required": ["c"]}]}]}},
    ]

    assert to_openapi(schema, openapi_version="3.0")["allOf"] == at_most_one
    assert to_openapi(schema, openapi_version="3.1.0")["allOf"] == at_most_one


def test_an_any_key_holding_a_validator_is_a_variable_key() -> None:
    """Only an Any of literal names expands; a mixed one is a variable key.

    Stringifying the members regardless emitted a property literally named
    ``"<class 'str'>"`` and demanded it, a name no input can carry.
    """
    from probatio import Any as AnyKey  # noqa: PLC0415
    from probatio import Required  # noqa: PLC0415

    result = to_openapi(Schema({Required(AnyKey("a", str)): int}))

    assert "<class 'str'>" not in str(result)
    assert result.get("properties", {}) == {}
    # Treated as a variable key, which is what to_json_schema already did.
    assert result["additionalProperties"] == {"type": "integer"}


def test_exclusive_group_renders_at_most_one() -> None:
    """An Exclusive group renders an at-most-one constraint, the same on both versions."""
    from probatio import Exclusive  # noqa: PLC0415

    schema = Schema({Exclusive("a", "e"): int, Exclusive("b", "e"): int})
    at_most_one = [{"not": {"anyOf": [{"required": ["a", "b"]}]}}]
    assert to_openapi(schema, openapi_version="3.0")["allOf"] == at_most_one
    assert to_openapi(schema, openapi_version="3.1.0")["allOf"] == at_most_one


def test_required_exclusive_group_renders_exactly_one() -> None:
    """A required Exclusive group with no default demands exactly one member."""
    from probatio import Exclusive  # noqa: PLC0415

    schema = Schema(
        {Exclusive("a", "e", required=True): int, Exclusive("b", "e"): int},
    )
    assert to_openapi(schema)["allOf"] == [
        {"oneOf": [{"required": ["a"]}, {"required": ["b"]}]},
    ]


def test_alias_key_expands_to_one_property_per_accepted_name() -> None:
    """An Alias key renders every accepted name as a property with the same schema."""
    from probatio.markers import Alias  # noqa: PLC0415

    result = to_openapi(Schema({Alias("name", "userName"): str}))
    assert result["properties"] == {
        "name": {"type": "string"},
        "userName": {"type": "string"},
    }
    assert "anyOf" not in result


def test_required_alias_demands_at_least_one_name() -> None:
    """A required Alias adds an at-least-one-name constraint over its accepted names."""
    from probatio.markers import Alias  # noqa: PLC0415

    result = to_openapi(Schema({Alias("name", "userName", required=True): str}))
    assert result["anyOf"] == [
        {"required": ["name"]},
        {"required": ["userName"]},
    ]


def test_required_alias_with_a_default_demands_no_name() -> None:
    """A required Alias carrying a default fills the empty case, so it demands no name."""
    from probatio.markers import Alias  # noqa: PLC0415

    result = to_openapi(
        Schema({Alias("name", "userName", required=True, default="x"): str}),
    )
    assert "anyOf" not in result
    assert result["properties"]["name"]["default"] == "x"
    assert result["properties"]["userName"]["default"] == "x"


def test_alias_without_canonical_leaves_the_canonical_name_open() -> None:
    """With accept_canonical=False the canonical name is dropped, so it takes any value."""
    from probatio.markers import Alias  # noqa: PLC0415

    result = to_openapi(
        Schema({Alias("name", "userName", accept_canonical=False): str}),
    )
    assert result["properties"] == {"userName": {"type": "string"}, "name": {}}


def test_inclusive_group_round_trips_through_openapi_3_1() -> None:
    """A 3.1 Inclusive group decodes back to an Inclusive group via from_openapi."""
    from probatio import Inclusive, from_openapi  # noqa: PLC0415

    document = to_openapi(
        Schema({Inclusive("a", "g"): int, Inclusive("b", "g"): int}),
        openapi_version="3.1.0",
    )
    rebuilt = from_openapi(document)
    assert rebuilt({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    assert rebuilt({}) == {}
    with pytest.raises(probatio.Invalid):
        rebuilt({"a": 1})


def test_strict_raises_on_an_unrepresentable_validator() -> None:
    """strict=True refuses a construct that would silently widen to an open schema."""
    from probatio.error import SchemaError  # noqa: PLC0415

    def opaque(value: Any) -> Any:
        return value

    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(Schema(opaque), strict=True)


def test_strict_raises_on_an_unrepresentable_enum_member() -> None:
    """strict=True refuses an enum member with no OpenAPI form."""
    from probatio import In  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    with pytest.raises(SchemaError, match="no OpenAPI form"):
        to_openapi(Schema(In([b"raw"])), strict=True)


def test_strict_raises_on_an_inexpressible_some_of() -> None:
    """strict=True refuses a SomeOf whose count OpenAPI cannot express."""
    from probatio import SomeOf  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema(SomeOf(validators=[int, str], min_valid=0, max_valid=1))
    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(schema, strict=True)


def test_strict_allows_a_faithfully_open_schema() -> None:
    """strict=True does not raise for object, which is faithfully the empty schema."""
    assert to_openapi(Schema(object), strict=True) == {}
    assert to_openapi(Schema({"a": object}), strict=True)["properties"]["a"] == {}


def test_object_renders_as_the_empty_schema() -> None:
    """``object`` accepts anything, and only the empty schema says so.

    voluptuous-openapi renders it as ``{"type": "object"}``, conflating Python's
    ``object`` with a JSON object; that document rejects ``1``, ``"x"``, ``[1]`` and
    ``None``, every one of which the validator accepts.
    """
    schema = Schema({"a": object})
    result = to_openapi(schema)
    assert result["properties"]["a"] == {}

    validator = jsonschema.Draft202012Validator(result)
    for value in (1, "x", [1], None, {"k": 1}):
        assert schema({"a": value}) == {"a": value}
        assert validator.is_valid({"a": value}), value


def test_an_open_value_is_not_typed_as_a_string() -> None:
    """An un-hinted callable widens to the empty schema, in every position.

    voluptuous-openapi stamps ``type: string`` on a property or item with no type,
    which rejects the numbers, lists and objects the validator lets through. The
    open schema stays open, and a marker's default or description on it is an
    annotation, not a reason to guess a type.
    """

    def anything(value: Any) -> Any:
        return value

    result = to_openapi(Schema({"a": anything}))
    assert result["properties"]["a"] == {}

    result = to_openapi(Schema([anything]))
    assert result["items"] == {}

    result = to_openapi(Schema(list))
    assert result == {"type": "array", "items": {}}

    result = to_openapi(
        Schema({probatio.Optional("a", default=1, description="anything"): object})
    )
    assert result["properties"]["a"] == {"default": 1, "description": "anything"}


def test_bare_bounds_are_typed_as_a_number() -> None:
    """A Range renders numeric bounds, so it is typed number, as the oracle does."""
    result = to_openapi(
        Schema({probatio.Optional("a", default=2): probatio.Range(min=1)})
    )
    assert result["properties"]["a"] == {"type": "number", "minimum": 1, "default": 2}


def test_a_mixed_enum_is_not_typed_as_a_string() -> None:
    """An enum pins its own values, whatever their types."""
    # voluptuous-openapi stamps ``type: string`` on it, which rejects the ``1``.
    schema = Schema({"a": probatio.In([1, "x"])})
    result = to_openapi(schema)
    assert result["properties"]["a"] == {"enum": [1, "x"]}

    validator = jsonschema.Draft202012Validator(result)
    for data in ({"a": 1}, {"a": "x"}):
        assert schema(data) == data
        assert validator.is_valid(data), data

    # A single-type enum keeps the type its members give it.
    result = to_openapi(Schema({"a": probatio.In(["x", "y"])}))
    assert result["properties"]["a"] == {"type": "string", "enum": ["x", "y"]}


def test_a_bare_length_renders_a_branch_per_sized_type() -> None:
    """A Length counts strings, arrays and objects; each gets its own bounds."""
    # voluptuous-openapi types it ``string``, rejecting the list and object the
    # validator accepts; an untyped ``minLength`` would constrain strings only.
    schema = Schema({"a": probatio.Length(min=1, max=2)})
    result = to_openapi(schema, strict=True)
    assert result["properties"]["a"] == {
        "anyOf": [
            {"type": "string", "minLength": 1, "maxLength": 2},
            {"type": "array", "minItems": 1, "maxItems": 2, "items": {}},
            {"type": "object", "minProperties": 1, "maxProperties": 2},
        ],
    }

    validator = jsonschema.Draft202012Validator(result)
    for value in ("x", [1], {"k": 1}, "xy"):
        assert schema({"a": value}) == {"a": value}
        assert validator.is_valid({"a": value}), value
    for value in ("", [], {}, "xyz", [1, 2, 3], 1, None, True):
        with pytest.raises(probatio.Invalid):
            schema({"a": value})
        assert not validator.is_valid({"a": value}), value

    # A single bound lands alone on each branch.
    assert to_openapi(Schema(probatio.Length(max=2)))["anyOf"] == [
        {"type": "string", "maxLength": 2},
        {"type": "array", "maxItems": 2, "items": {}},
        {"type": "object", "maxProperties": 2},
    ]

    # With no bounds a Length never measures the value, so it accepts anything.
    assert Schema(probatio.Length())(1) == 1
    assert to_openapi(Schema(probatio.Length())) == {}

    # Beside a type the bounds land on that type's keyword, as before.
    assert to_openapi(Schema(probatio.All(str, probatio.Length(min=1)))) == {
        "type": "string",
        "minLength": 1,
    }


def test_length_bounds_without_a_sized_sibling_keep_their_branches() -> None:
    """An All that gives a Length no sized type intersects it with the branches."""
    sized = {
        "anyOf": [
            {"type": "string", "minLength": 1},
            {"type": "array", "minItems": 1, "items": {}},
            {"type": "object", "minProperties": 1},
        ],
    }
    # Merged raw, ``minLength`` would constrain strings only, and the number or
    # empty list the validator rejects would pass the document.
    assert to_openapi(Schema(probatio.All(probatio.Length(min=1)))) == sized

    schema = Schema(probatio.All(probatio.In([1, "x"]), probatio.Length(min=1)))
    result = to_openapi(schema)
    assert result == {"allOf": [{"enum": [1, "x"]}, sized]}
    validator = jsonschema.Draft202012Validator(result)
    assert schema("x") == "x"
    assert validator.is_valid("x")
    with pytest.raises(probatio.Invalid):
        schema(1)
    assert not validator.is_valid(1)

    # A type with no length satisfies nothing, and neither does the document.
    schema = Schema(probatio.All(probatio.Range(min=1), probatio.Length(min=2)))
    result = to_openapi(schema)
    assert result == {
        "allOf": [
            {"type": "number", "minimum": 1},
            {
                "anyOf": [
                    {"type": "string", "minLength": 2},
                    {"type": "array", "minItems": 2, "items": {}},
                    {"type": "object", "minProperties": 2},
                ],
            },
        ],
    }
    validator = jsonschema.Draft202012Validator(result)
    for value in (5, "abc", [1, 2]):
        with pytest.raises(probatio.Invalid):
            schema(value)
        assert not validator.is_valid(value), value


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_conflicting_ranges_keep_their_number_type_under_all_of(version: str) -> None:
    """Each bound in an ``allOf`` fallback stays typed, so a string is turned away."""
    schema = Schema(probatio.All(probatio.Range(min=1), probatio.Range(min=2)))
    result = to_openapi(schema, openapi_version=version, strict=True)

    assert result == {
        "allOf": [{"type": "number", "minimum": 1}, {"type": "number", "minimum": 2}],
    }
    with pytest.raises(probatio.Invalid):
        schema("a")
    assert not jsonschema.Draft202012Validator(result).is_valid("a")


def test_custom_serializer_still_overrides_a_length_inside_an_all() -> None:
    """The merge takes a Length's bounds raw, but a custom rendering wins first."""

    def custom(node: Any) -> Any:
        if isinstance(node, probatio.Length):
            return {"type": "string", "x-length": "custom"}
        return UNSUPPORTED

    result = to_openapi(
        Schema(probatio.All(str, probatio.Length(min=1))), custom_serializer=custom
    )
    assert result == {"type": "string", "x-length": "custom"}


def test_match_keeps_its_string_type() -> None:
    """A Match rejects non-strings, and a pattern alone would not."""
    from probatio import Match  # noqa: PLC0415

    schema = Schema({"a": Match("^x")})
    result = to_openapi(schema)
    assert result["properties"]["a"] == {"type": "string", "pattern": "^x"}
    assert to_openapi(Schema(Match("^x"))) == {"type": "string", "pattern": "^x"}

    validator = jsonschema.Draft202012Validator(result)
    with pytest.raises(probatio.Invalid):
        schema({"a": 1})
    assert not validator.is_valid({"a": 1})


def test_an_open_value_under_a_variable_key_folds_to_an_open_object() -> None:
    """``{}`` and ``true`` say the same thing for additionalProperties."""

    def anything(value: Any) -> Any:
        return value

    assert to_openapi(Schema({str: anything}))["additionalProperties"] is True
    assert to_openapi(Schema({str: object}))["additionalProperties"] is True


def test_non_strict_still_widens_by_default() -> None:
    """Without strict, an unrepresentable construct still widens to an open schema."""

    def opaque(value: Any) -> Any:
        return value

    assert to_openapi(Schema(opaque)) == {}


def test_decoded_pattern_emits_an_unanchored_openapi_pattern() -> None:
    """OpenAPI pattern is an unanchored search too, so it round-trips as written."""
    from probatio import from_json_schema  # noqa: PLC0415

    decoded = from_json_schema({"type": "string", "pattern": "x"})
    assert to_openapi(decoded)["pattern"] == "x"


def test_remove_extra_mapping_with_a_partial_key_renders_open() -> None:
    """REMOVE_EXTRA accepts a key the validator misses, with any value at all."""
    from probatio import REMOVE_EXTRA  # noqa: PLC0415

    encoded = to_openapi(Schema({int: int}, extra=REMOVE_EXTRA))
    assert encoded["additionalProperties"] is True


def test_remove_extra_mapping_with_a_str_key_keeps_its_value_schema() -> None:
    """A str key covers every property name, so its value schema still applies."""
    from probatio import REMOVE_EXTRA  # noqa: PLC0415

    encoded = to_openapi(Schema({str: int}, extra=REMOVE_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_strict_refuses_a_partial_key_on_an_open_mapping() -> None:
    """Dropping the value constraint is a widening, which strict mode refuses."""
    from probatio import REMOVE_EXTRA  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({int: int}, extra=REMOVE_EXTRA)
    assert to_openapi(schema)["additionalProperties"] is True
    with pytest.raises(SchemaError, match="partial variable key"):
        to_openapi(schema, strict=True)


def test_strict_refuses_a_partial_key_whose_value_is_an_open_object() -> None:
    """The open-object shortcut drops the value constraint too, so strict refuses.

    ``{In(["a"]): dict}`` requires the matched value to be an object, which
    ``additionalProperties: true`` does not, whichever branch emitted it.
    """
    from probatio import REMOVE_EXTRA, In  # noqa: PLC0415
    from probatio.error import SchemaError  # noqa: PLC0415

    schema = Schema({In(["a"]): dict}, extra=REMOVE_EXTRA)
    assert to_openapi(schema)["additionalProperties"] is True
    with pytest.raises(SchemaError, match="partial variable key"):
        to_openapi(schema, strict=True)


def test_extra_marker_is_a_universal_key() -> None:
    """Extra catches every unmatched key, so its value schema covers them all."""
    from probatio import REMOVE_EXTRA, Extra  # noqa: PLC0415

    encoded = to_openapi(Schema({Extra: int}, extra=REMOVE_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_a_partial_key_does_not_undo_a_universal_one() -> None:
    """Universality is decided across the mapping, not one entry at a time."""
    from probatio import REMOVE_EXTRA  # noqa: PLC0415

    encoded = to_openapi(Schema({str: int, int: str}, extra=REMOVE_EXTRA))
    assert encoded["additionalProperties"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}]
    }


def test_several_variable_keys_merge_into_any_of() -> None:
    """Taking the first would reject what the other keys accept."""
    from probatio import REMOVE_EXTRA  # noqa: PLC0415

    encoded = to_openapi(Schema({int: int, str: str}, extra=REMOVE_EXTRA))
    assert encoded["additionalProperties"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}]
    }


def test_transparent_wrapper_key_is_still_universal() -> None:
    """Msg only swaps the error message, so its value schema stays representable."""
    from probatio import REMOVE_EXTRA, Msg  # noqa: PLC0415

    encoded = to_openapi(Schema({Msg(str, "key"): int}, extra=REMOVE_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_open_mapping_with_a_universal_key_keeps_its_value_schema() -> None:
    """ALLOW_EXTRA seeds an open object, but a str key still matches every name."""
    from probatio import ALLOW_EXTRA  # noqa: PLC0415

    encoded = to_openapi(Schema({str: int}, extra=ALLOW_EXTRA))
    assert encoded["additionalProperties"] == {"type": "integer"}


def test_a_key_validator_becomes_property_names_on_3_1() -> None:
    """OpenAPI 3.1 is JSON Schema, so a key constraint renders as propertyNames."""
    schema = Schema({probatio.Match(r"^a"): int})

    document = to_openapi(schema, openapi_version="3.1.0", strict=True)

    assert document == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
        "propertyNames": {"type": "string", "pattern": "^a"},
    }
    assert document["propertyNames"] == probatio.to_json_schema(schema)["propertyNames"]
    assert _validates(document, "3.1.0", {"ab": 1})
    assert not _validates(document, "3.1.0", {"b": 1})


def test_a_key_validator_is_reported_as_dropped_on_3_0() -> None:
    """OpenAPI 3.0 has no propertyNames, so the key constraint is a widening."""
    schema = Schema({probatio.Match(r"^a"): int})

    document = to_openapi(schema)

    assert document == {"type": "object", "additionalProperties": {"type": "integer"}}
    assert _validates(document, "3.0", {"b": 1})
    assert not _accepts(schema, {"b": 1})
    with pytest.raises(probatio.SchemaError, match="no propertyNames keyword"):
        to_openapi(schema, strict=True)


_CONVERTING_UNION = probatio.Any(probatio.Coerce(int), probatio.Match(r"^x"))


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("key", "refusal"),
    [
        (_CONVERTING_UNION, "cannot match a property name"),
        # The ``All`` itself is cut at the union, which may hand on an integer.
        (probatio.All(str, _CONVERTING_UNION), "a converter after another part"),
    ],
    ids=["alone", "merged beside type string"],
)
def test_a_key_union_with_a_converting_branch_is_dropped(
    key: object, refusal: str, version: str
) -> None:
    """A union branch no name satisfies may still take names by converting them."""
    schema = Schema({key: int})

    document = to_openapi(schema, openapi_version=version)

    assert "propertyNames" not in document
    assert _accepts(schema, {"1": 1})
    assert _validates(document, version, {"1": 1})
    with pytest.raises(probatio.SchemaError, match=refusal):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("mapping", "paired"),
    [
        ({probatio.Match(r"^a"): int, probatio.Match(r"^b"): str}, False),
        ({str: object, probatio.Match(r"^a"): int}, False),
        ({probatio.Match(r"^a"): object, str: int}, False),
        ({str: int, probatio.Extra: str}, False),
        ({str: int, probatio.Match(r"^a"): int}, True),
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
    mapping: dict[Any, Any],
    paired: bool,  # noqa: FBT001
    version: str,
) -> None:
    """One ``additionalProperties`` forgets which value goes with which key."""
    schema = Schema(mapping)

    if paired:
        to_openapi(schema, openapi_version=version, strict=True)
    else:
        with pytest.raises(probatio.SchemaError, match="hold for different names"):
            to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_lost_pairing_keeps_an_exactly_one_from_narrowing(version: str) -> None:
    """A branch that merges unpaired values is wider, so strict refuses the ``oneOf``."""
    schema = Schema(
        probatio.SomeOf(
            [{str: int, probatio.In(["A"], fold_case=True): str}, {str: str}],
            min_valid=1,
            max_valid=1,
        ),
    )

    assert _accepts(schema, {"x": "s"})
    with pytest.raises(probatio.SchemaError, match="hold for different names"):
        to_openapi(schema, openapi_version=version, strict=True)


def _identity(value: object) -> object:
    """Return the value unchanged: a key callable with no rendering."""
    return value


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "mapping",
    [
        {str: int, probatio.In(["A"], fold_case=True): int},
        {probatio.Forbidden(str): object, _identity: int},
    ],
    ids=["beside a universal key", "behind a forbidden universal key"],
)
def test_a_moot_key_is_never_rendered(mapping: dict[Any, Any], version: str) -> None:
    """A key whose constraint cannot matter is not rendered, so strict does not refuse."""
    document = to_openapi(Schema(mapping), openapi_version=version, strict=True)

    assert "propertyNames" not in document


class _PlainEnum(Enum):
    """An enum whose members keep ``object``'s identity equality."""

    MEMBER = 1


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("key", [1, None, 1.5, True, (1,), _PlainEnum.MEMBER], ids=repr)
def test_a_non_string_literal_key_adds_nothing(key: object, version: str) -> None:
    """A literal no property name can equal is skipped, as ``to_json_schema`` does."""
    schema = Schema({"a": int, key: str})

    document = to_openapi(schema, openapi_version=version, strict=True)

    assert document == {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "additionalProperties": False,
    }
    assert not _validates(document, version, {"a": 1, "x": "y"})


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_literal_key_that_may_equal_a_name_never_narrows(version: str) -> None:
    """``UserString("a")`` matches the name ``a``, so the object stays open to it."""
    schema = Schema({collections.UserString("a"): int})
    document = to_openapi(schema, openapi_version=version)

    assert _accepts(schema, {"a": 1})
    assert _validates(document, version, {"a": 1})
    with pytest.raises(probatio.SchemaError, match="cannot represent"):
        to_openapi(schema, openapi_version=version, strict=True)


class _NameSubclass(str):
    """A ``str`` subclass, a key that spells its own name."""

    __slots__ = ()


class _NameEnum(StrEnum):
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
    "Remove": probatio.Remove,
    "Required": probatio.Required,
    "Optional": probatio.Optional,
    "Forbidden": probatio.Forbidden,
    "bare": lambda key: key,
}
_STRING_LIKE_NEIGHBOURS: dict[str, dict[Any, Any]] = {
    "alone": {},
    "Forbidden(str)": {probatio.Forbidden(str): object},
    "Extra": {probatio.Extra: str},
    "str key": {str: str},
    "Any of names": {probatio.Optional(probatio.Any("a", "b")): str},
    "Remove(str)": {probatio.Remove(str): str},
}
_STRING_LIKE_SAMPLES = [{}, {"a": 1}, {"a": "x"}, {"b": 1}, {"b": "x"}]


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "extra", [probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA, probatio.PREVENT_EXTRA]
)
@pytest.mark.parametrize(
    "neighbours", _STRING_LIKE_NEIGHBOURS.values(), ids=list(_STRING_LIKE_NEIGHBOURS)
)
@pytest.mark.parametrize(
    "marker", _STRING_LIKE_MARKERS.values(), ids=list(_STRING_LIKE_MARKERS)
)
@pytest.mark.parametrize("key", _STRING_LIKE_KEYS.values(), ids=list(_STRING_LIKE_KEYS))
def test_a_key_equal_to_a_name_never_narrows(
    key: Any,
    marker: Callable[[Any], Any],
    neighbours: dict[Any, Any],
    extra: int,
    version: str,
) -> None:
    """A key equal to a name, not a ``str``, renders exact or wider, and strict sees it."""
    schema = Schema({marker(key): int, **neighbours}, extra=extra)
    document = to_openapi(schema, openapi_version=version)

    exact = True
    for sample in _STRING_LIKE_SAMPLES:
        accepted = _accepts(schema, dict(sample))
        valid = _validates(document, version, sample)
        assert valid or not accepted, sample
        exact = exact and valid == accepted

    if not exact:
        with pytest.raises(probatio.SchemaError):
            to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_required_non_string_literal_key_is_reported(version: str) -> None:
    """A required literal no property name can equal rejects every object."""
    with pytest.raises(probatio.SchemaError, match="no property name can be"):
        to_openapi(
            Schema({probatio.Required(1): str}), openapi_version=version, strict=True
        )


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_key_no_property_name_can_match_is_reported(version: str) -> None:
    """An int key renders no key schema a JSON name can meet, so strict refuses."""
    schema = Schema({int: int})

    assert to_openapi(schema, openapi_version=version) == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
    }
    with pytest.raises(probatio.SchemaError, match="cannot match a property name"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("key", [str, probatio.Extra, object], ids=repr)
def test_a_universal_key_constrains_no_name(key: object, version: str) -> None:
    """A key that matches every name has nothing to drop, on either version."""
    document = to_openapi(Schema({key: int}), openapi_version=version, strict=True)

    assert "propertyNames" not in document


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "schema",
    [
        Schema({"z": str, probatio.Match(r"^a"): int}),
        Schema({probatio.Match(r"^a"): int}, extra=probatio.ALLOW_EXTRA),
    ],
    ids=["beside a declared property", "on an open mapping"],
)
def test_a_key_validator_not_every_name_reaches_is_reported(
    schema: Schema, version: str
) -> None:
    """propertyNames would reject a name the mapping accepts, so it is dropped."""
    document = to_openapi(schema, openapi_version=version)

    assert "propertyNames" not in document
    with pytest.raises(probatio.SchemaError, match="cannot represent"):
        to_openapi(schema, openapi_version=version, strict=True)


def test_two_key_validators_combine_into_any_of_on_3_1() -> None:
    """The engine takes a name either key matches, so the key schemas unite."""
    # One value schema for both, so merging the values loses no pairing.
    schema = Schema({probatio.Match(r"^a"): int, probatio.In(["x", "y"]): int})

    document = to_openapi(schema, openapi_version="3.1.0", strict=True)

    assert document["propertyNames"] == {
        "anyOf": [
            {"type": "string", "pattern": "^a"},
            {"type": "string", "enum": ["x", "y"]},
        ]
    }


def test_property_names_round_trip_through_from_openapi() -> None:
    """A 3.1 propertyNames decodes back into the key constraint it came from."""
    schema = Schema({probatio.Match(r"^a"): int})

    decoded = probatio.from_openapi(to_openapi(schema, openapi_version="3.1.0"))

    assert decoded({"ab": 1}) == {"ab": 1}
    with pytest.raises(probatio.Invalid):
        decoded({"b": 1})


def _openapi_document_accepts(schema: Schema, value: Any, version: str) -> bool:
    """Whether the document ``to_openapi`` emits for the schema accepts the value."""
    document = to_openapi(schema, openapi_version=version)
    return jsonschema.Draft202012Validator(document).is_valid(value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "accepted"),
    [
        pytest.param(probatio.Equal([1, 2]), [1, 2], id="equal_list"),
        pytest.param(probatio.Equal({"a": 1}), {"a": 1}, id="equal_dict"),
        pytest.param(probatio.Literal([1, 2]), [1, 2], id="literal_list"),
        pytest.param(probatio.In([[1, 2], [3]]), [3], id="in_lists"),
        pytest.param(probatio.In([{"a": 1}]), {"a": 1}, id="in_dicts"),
        pytest.param(probatio.In([[1], [1, 2]]), [1, 2], id="in_nested"),
        pytest.param(probatio.In([None, [1]]), [1], id="in_null_and_list"),
    ],
)
def test_enum_of_non_scalar_members_carries_no_type(
    validator: Any, accepted: Any, version: str
) -> None:
    """A list or dict member has no scalar type, so the enum is not stamped with one."""
    schema = Schema(validator)

    assert schema(accepted) == accepted
    assert "type" not in to_openapi(schema, openapi_version=version)
    assert _openapi_document_accepts(schema, accepted, version)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("members", "expected_type"),
    [
        pytest.param(["a", "b"], "string", id="strings"),
        pytest.param([1, 2], "integer", id="integers"),
        pytest.param([1.5, 2.5], "number", id="numbers"),
        pytest.param([True, False], "boolean", id="booleans"),
    ],
)
def test_enum_of_one_scalar_type_keeps_its_type(
    members: list[Any], expected_type: str, version: str
) -> None:
    """An enum whose members share a scalar type is still labelled with it."""
    document = to_openapi(Schema(probatio.In(members)), openapi_version=version)

    assert document["type"] == expected_type
    assert document["enum"] == members


class _Mode(StrEnum):
    """A string enum, whose members are strings to a document."""

    AUTO = "auto"
    MANUAL = "manual"


class _Level(IntEnum):
    """An integer enum, whose members are integers to a document."""

    LOW = 1
    HIGH = 2


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("members", "expected_type", "expected_enum"),
    [
        pytest.param(list(_Mode), "string", ["auto", "manual"], id="str_enum"),
        pytest.param(list(_Level), "integer", [1, 2], id="int_enum"),
        pytest.param([_Level.LOW, 2], "integer", [1, 2], id="int_enum_and_int"),
    ],
)
def test_enum_members_of_a_scalar_subclass_are_typed_as_the_scalar(
    members: list[Any], expected_type: str, expected_enum: list[Any], version: str
) -> None:
    """A ``StrEnum`` or ``IntEnum`` member is labelled by the scalar it subclasses."""
    document = to_openapi(Schema(probatio.In(members)), openapi_version=version)

    assert document["type"] == expected_type
    assert json.loads(json.dumps(document["enum"])) == expected_enum


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "members",
    [
        pytest.param([], id="empty"),
        pytest.param([None], id="null_only"),
        pytest.param(["a", 1], id="mixed_scalars"),
        pytest.param(["a", [1]], id="string_and_list"),
    ],
)
def test_enum_without_a_single_scalar_type_stays_untyped(
    members: list[Any], version: str
) -> None:
    """No member type, or more than one, leaves the enum without a type."""
    document = to_openapi(Schema(probatio.In(members)), openapi_version=version)

    assert "type" not in document


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "accepted"),
    [
        pytest.param(probatio.In(["A"], fold_case=True), "a", id="fold_case"),
        pytest.param(probatio.In(["a b"], space="_"), "a_b", id="space"),
    ],
)
def test_in_with_normalizing_options_widens_to_a_string(
    validator: Any, accepted: str, version: str
) -> None:
    """An In that folds case or spacing renders a string, not an exact enum."""
    schema = Schema(validator)

    assert to_openapi(schema, openapi_version=version) == {"type": "string"}
    assert _openapi_document_accepts(schema, accepted, version)
    with pytest.raises(probatio.SchemaError, match="normalizes the case or spacing"):
        to_openapi(schema, openapi_version=version, strict=True)


def test_in_with_normalizing_options_and_mixed_members_widens_to_open() -> None:
    """A non-string member means no type is certain, so the schema is open."""
    schema = Schema(probatio.In(["A", 1], fold_case=True))

    assert to_openapi(schema) == {}
    with pytest.raises(probatio.SchemaError):
        to_openapi(schema, strict=True)


def test_in_with_normalizing_options_keeps_nullability_on_the_wider_schema() -> None:
    """Widening a folded In inside a Maybe still admits null."""
    schema = Schema(probatio.Maybe(probatio.In(["A"], fold_case=True)))

    assert to_openapi(schema) == {"type": "string", "nullable": True}


def test_in_whose_options_cannot_matter_keeps_the_exact_enum() -> None:
    """Options only act on strings, so an In without any renders an exact enum."""
    schema = Schema(probatio.In([1, 2], fold_case=True))

    assert to_openapi(schema, strict=True) == {"type": "integer", "enum": [1, 2]}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("pattern", "accepted"),
    [
        pytest.param(re.compile("a", re.IGNORECASE), "A", id="ignorecase"),
        pytest.param(re.compile("a b", re.VERBOSE), "ab", id="verbose"),
        pytest.param(re.compile("a.b", re.DOTALL), "a\nb", id="dotall"),
        pytest.param(re.compile("a$", re.MULTILINE), "a\nb", id="multiline"),
        pytest.param(re.compile("(?i)a"), "A", id="inline_global"),
        pytest.param(re.compile("(?i:a)b"), "Ab", id="inline_scoped"),
    ],
)
def test_match_drops_a_pattern_whose_flags_change_what_it_matches(
    pattern: re.Pattern[str], accepted: str, version: str
) -> None:
    """A flag with no plain ``pattern`` spelling drops the pattern."""
    schema = Schema(probatio.Match(pattern))

    assert schema(accepted) == accepted
    assert to_openapi(schema, openapi_version=version) == {"type": "string"}
    with pytest.raises(probatio.SchemaError, match="pattern"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize(
    "pattern",
    [
        pytest.param(re.compile("a"), id="no_flags"),
        pytest.param(re.compile("a", re.UNICODE), id="unicode"),
        pytest.param(re.compile(r"\w+", re.ASCII), id="ascii_word"),
    ],
)
def test_match_keeps_a_pattern_whose_flags_change_nothing(
    pattern: re.Pattern[str],
) -> None:
    """A flagless pattern, or one only the default UNICODE flag marks, is kept."""
    assert to_openapi(Schema(probatio.Match(pattern)), strict=True) == {
        "type": "string",
        "pattern": f"^(?:{pattern.pattern})",
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_match_keeps_a_digit_pattern_ecma_reads_narrower(version: str) -> None:
    r"""ECMA's ASCII ``\d`` turns ``"٣"`` away, a named narrowing strict mode lets be."""
    schema = Schema(probatio.Match(r"^\d+$"))

    assert to_openapi(schema, openapi_version=version, strict=True) == {
        "type": "string",
        "pattern": r"^\d+$",
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "source",
    [
        pytest.param(r"^\D+$", id="non_digit"),
        pytest.param(r"^[^\d]+$", id="negated_class"),
    ],
)
def test_match_drops_a_pattern_ecma_reads_wider(source: str, version: str) -> None:
    r"""ECMA's ``\D`` takes ``"٣"``, which ``Match`` rejects: dropped and reported."""
    schema = Schema(probatio.Match(source))

    assert to_openapi(schema, openapi_version=version) == {"type": "string"}
    with pytest.raises(probatio.SchemaError, match="pattern"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_match_spells_out_its_whitespace(version: str) -> None:
    r"""Python's ``\S`` goes as the whitespace it excludes, which ECMA lists alike."""
    schema = Schema(probatio.Match(re.compile(r"^\S+$", re.ASCII)))

    assert to_openapi(schema, openapi_version=version, strict=True) == {
        "type": "string",
        "pattern": r"^[^\t\n\x0b\x0c\r ]+$",
    }


def test_match_keeps_a_backspace_class_and_an_ascii_pattern() -> None:
    r"""``[\b]`` is a backspace in both dialects; ``re.ASCII`` reads ``\D`` as ECMA."""
    assert to_openapi(Schema(probatio.Match(r"^[\b]$")), strict=True) == {
        "type": "string",
        "pattern": r"^[\b]$",
    }
    ascii_only = Schema(probatio.Match(re.compile(r"^\D\b", re.ASCII)))
    assert to_openapi(ascii_only, strict=True) == {
        "type": "string",
        "pattern": r"^\D\b",
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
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
        pytest.param([probatio.Lower, int], 1, id="bare_format"),
    ],
)
def test_an_exactly_one_some_of_over_a_format_falls_back(
    branches: list[object], value: object, version: str
) -> None:
    """A ``format`` is an annotation, so ``oneOf`` would see two branches match."""
    schema = Schema(probatio.SomeOf(branches, min_valid=1, max_valid=1))
    document = to_openapi(schema, openapi_version=version)

    assert _accepts(schema, value)
    assert "oneOf" not in document
    assert _validates(document, version, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_strict_refuses_an_exactly_one_some_of_over_a_format(version: str) -> None:
    """The ``anyOf`` fallback passes what two branches match, which strict refuses."""
    schema = Schema(probatio.SomeOf([Url(), FqdnUrl()], min_valid=1, max_valid=1))

    with pytest.raises(probatio.SchemaError, match="exactly-one SomeOf"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_an_exactly_one_some_of_over_an_ascii_digit_pattern_falls_back(
    version: str,
) -> None:
    r"""ECMA's ``\d`` misses ``"٣"``, so ``oneOf`` would count one match, not two."""
    branches = [probatio.Match(r"^\d+$"), str]
    schema = Schema(probatio.SomeOf(branches, min_valid=1, max_valid=1))

    assert to_openapi(schema, openapi_version=version) == {
        "anyOf": [{"type": "string", "pattern": r"^\d+$"}, {"type": "string"}]
    }
    with pytest.raises(probatio.SchemaError, match="exactly-one SomeOf"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("source", "expected", "suffixed"),
    [
        pytest.param("a", "^(?:a)", "ba", id="plain"),
        pytest.param("a|b", "^(?:a|b)", "xb", id="alternation"),
        pytest.param("^a", "^a", "ba", id="already_anchored"),
        pytest.param("^a|b", "^(?:^a|b)", "xb", id="anchor_on_one_alternative"),
        pytest.param("^(a|b)", "^(a|b)", "xb", id="alternation_in_a_group"),
        pytest.param("^[|]b", "^[|]b", "x|b", id="bar_in_a_class"),
        pytest.param(r"^a\|b", r"^a\|b", "xa|b", id="escaped_bar"),
    ],
)
def test_match_pattern_is_anchored_at_the_start(
    source: str, expected: str, suffixed: str, version: str
) -> None:
    """``Match`` anchors at the start and ``pattern`` searches, so the anchor is written."""
    schema = Schema(probatio.Match(source))
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert document == {"type": "string", "pattern": expected}
    with pytest.raises(probatio.Invalid):
        schema(suffixed)
    assert not jsonschema.Draft202012Validator(document).is_valid(suffixed)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("(?P<n>a)", id="named_group"),
        pytest.param(r"\\*+", id="possessive_after_a_literal_backslash"),
        pytest.param("^[])]a|b", id="class_opening_with_a_bracket"),
    ],
)
def test_match_with_python_only_syntax_drops_its_pattern(source: str) -> None:
    """Python-only syntax has no ECMA-262 spelling, so it never reaches the document."""
    schema = Schema(probatio.Match(source))

    assert to_openapi(schema) == {"type": "string"}
    with pytest.raises(probatio.SchemaError, match="pattern"):
        to_openapi(schema, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_in_reads_an_iterator_container_once(version: str) -> None:
    """An ``In`` over an iterator still lists its members when an option is set."""
    document = to_openapi(
        Schema(probatio.In(iter([1, 2]), fold_case=True)), openapi_version=version
    )

    assert document == {"type": "integer", "enum": [1, 2]}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("container", "expected"),
    [
        pytest.param([(1, 2)], {}, id="tuple_only"),
        pytest.param([2, (1, 2)], {"not": {"enum": [2]}}, id="tuple_beside_int"),
    ],
)
def test_not_in_leaves_out_a_member_no_json_value_equals(
    container: list[Any], expected: dict[str, Any], version: str
) -> None:
    """A member whose JSON form differs from it is not excluded by the document."""
    document = to_openapi(Schema(probatio.NotIn(container)), openapi_version=version)

    assert document == expected
    assert Schema(probatio.NotIn(container))([1, 2]) == [1, 2]


def test_strict_refuses_a_not_in_member_no_json_value_equals() -> None:
    """Leaving a member out of the ``not`` widens, which strict mode reports."""
    with pytest.raises(probatio.SchemaError, match="NotIn member"):
        to_openapi(Schema(probatio.NotIn([(1, 2)])), strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("container", "expected", "rejected"),
    [
        pytest.param([1], [1, True], [1, 1.0, True], id="one"),
        pytest.param([0.0], [0.0, False], [0, 0.0, False], id="zero_float"),
        pytest.param([True], [True, 1], [True, 1, 1.0], id="true"),
        pytest.param([False], [False, 0], [False, 0, 0.0], id="false"),
        pytest.param([2], [2], [2, 2.0], id="no_twin"),
    ],
)
def test_not_in_excludes_what_python_equates_across_types(
    container: list[Any], expected: list[Any], rejected: list[Any], version: str
) -> None:
    """``NotIn([1])`` rejects ``True`` and ``1.0``, and so does the document.

    The enum stands under the ``not`` without a type: on 3.0 ``type: integer``
    leaves ``1.0`` out of the excluded set.
    """
    schema = Schema(probatio.NotIn(container))
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert document == {"not": {"enum": expected}}
    _REFERENCE_VALIDATOR[version].check_schema(document)
    for value in rejected:
        assert not _accepts(schema, value)
        assert not _validates(document, version, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_not_in_reports_a_container_member_it_cannot_expand(version: str) -> None:
    """``NotIn([[1]])`` also rejects ``[True]``, which the document lets through."""
    schema = Schema(probatio.NotIn([[1]]))
    document = to_openapi(schema, openapi_version=version)

    assert not _accepts(schema, [True])
    assert _validates(document, version, [True])
    with pytest.raises(probatio.SchemaError, match="NotIn member holding a value"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("value", [None, {}, {"a": 1}, "a"])
def test_maybe_of_an_empty_in_is_null_alone_on_3_0(value: Any) -> None:
    """Nothing or null is null, not the nullable object that takes every object."""
    schema = Schema(probatio.Maybe(probatio.In([])))
    document = to_openapi(schema, strict=True)

    assert document == {"enum": [None], "nullable": True}
    OAS30Validator.check_schema(document)
    assert _validates(document, "3.0", value) == _accepts(schema, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_not_in_with_no_members_accepts_everything(version: str) -> None:
    """Nothing to exclude is the empty schema, never an empty enum."""
    assert to_openapi(Schema(probatio.NotIn([])), openapi_version=version) == {}


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        pytest.param("3.0", {"not": {}}, id="3.0"),
        pytest.param("3.1.0", {"enum": []}, id="3.1"),
    ],
)
def test_in_with_no_members_accepts_nothing(
    version: str, expected: dict[str, Any]
) -> None:
    """3.0 wants a non-empty enum, so an empty ``In`` takes its spelling of nothing."""
    document = to_openapi(Schema(probatio.In([])), openapi_version=version)

    assert document == expected
    _REFERENCE_VALIDATOR[version].check_schema(document)
    assert not _validates(document, version, "a")


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_in_keeps_its_enum_where_python_equates_across_types(version: str) -> None:
    """``In([1])`` takes ``True`` too, a narrowing the document is allowed."""
    document = to_openapi(
        Schema(probatio.In([1])), openapi_version=version, strict=True
    )

    assert document == {"type": "integer", "enum": [1]}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "other", "value"),
    [
        pytest.param(probatio.In([1]), bool, True, id="in"),
        pytest.param(probatio.Equal(True), int, 1, id="equal"),
        pytest.param(1, bool, True, id="literal_value"),
        pytest.param(probatio.In([[1]]), list, [True], id="container"),
    ],
)
def test_exactly_one_over_a_branch_equal_across_types_is_any_of(
    validator: Any, other: type, value: Any, version: str
) -> None:
    """A value both branches take in Python matches one in JSON, so no ``oneOf``."""
    schema = Schema(probatio.SomeOf([validator, other], min_valid=1, max_valid=1))
    document = to_openapi(schema, openapi_version=version)

    # Both branches take the value, so the schema rejects it. A ``oneOf`` would
    # see one match and accept it, silently.
    assert not _accepts(schema, value)
    assert "oneOf" not in document
    _REFERENCE_VALIDATOR[version].check_schema(document)
    with pytest.raises(probatio.SchemaError, match="exactly-one SomeOf"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(probatio.In([2]), id="in"),
        pytest.param(probatio.Equal(2), id="equal"),
        pytest.param(2, id="literal_value"),
        pytest.param(probatio.from_json_schema({"const": 2}), id="decoded_const"),
    ],
)
def test_exactly_one_over_an_integer_enum_is_any_of_on_3_0(validator: Any) -> None:
    """3.0's ``integer`` turns ``2.0`` away, so only the float branch would match."""
    schema = Schema(probatio.SomeOf([validator, float], min_valid=1, max_valid=1))
    document = to_openapi(schema)

    # ``2 == 2.0``, so both branches take it and the schema rejects it.
    assert not _accepts(schema, 2.0)
    assert "oneOf" not in document
    with pytest.raises(probatio.SchemaError, match="exactly-one SomeOf"):
        to_openapi(schema, strict=True)


def test_exactly_one_over_an_integer_enum_stays_one_of_on_3_1() -> None:
    """3.1's ``integer`` takes ``2.0``, so the ``oneOf`` counts both matches."""
    schema = Schema(
        probatio.SomeOf([probatio.In([2]), float], min_valid=1, max_valid=1)
    )
    document = to_openapi(schema, openapi_version="3.1.0", strict=True)

    assert list(document) == ["oneOf"]
    assert not _validates(document, "3.1.0", 2.0)


def test_a_decoded_not_over_an_integer_const_opens_on_3_0() -> None:
    """``not: {type: integer, enum: [0]}`` would let ``0.0`` through on 3.0."""
    schema = probatio.from_json_schema({"not": {"const": 0}})

    assert not _accepts(schema, 0.0)
    assert to_openapi(schema) == {}
    with pytest.raises(probatio.SchemaError, match="not whose subschema"):
        to_openapi(schema, strict=True)


def test_a_decoded_not_over_an_integer_const_stays_on_3_1() -> None:
    """3.1 keeps the ``const``, which excludes ``0.0`` as well."""
    schema = probatio.from_json_schema({"not": {"const": 0}})
    document = to_openapi(schema, openapi_version="3.1.0", strict=True)

    assert document == {"not": {"const": 0}}
    assert not _validates(document, "3.1.0", 0.0)


def test_a_decoded_integer_keeps_its_type_on_3_0_under_strict() -> None:
    """A decoded ``integer`` stays ``type: integer`` on 3.0, as ``In([2])`` does."""
    # The decoder reads ``integer`` the JSON Schema way and takes ``2.0``; a 3.0
    # ``integer`` does not. That is the whole-float narrowing an integer enum has
    # on 3.0 too, which strict lets pass.
    schema = probatio.from_openapi({"type": "integer"})

    assert _accepts(schema, 2.0)
    assert to_openapi(schema, strict=True) == {"type": "integer"}


@pytest.mark.parametrize(
    ("document", "opened", "reason"),
    [
        pytest.param({"not": {"type": "integer"}}, {}, "not whose subschema", id="not"),
        pytest.param(
            {"oneOf": [{"type": "integer"}, {"type": "number"}]},
            {"anyOf": [{"type": "integer"}, {"type": "number"}]},
            "exactly-one",
            id="one_of",
        ),
    ],
)
def test_a_decoded_integer_under_a_negation_widens_on_3_0(
    document: dict[str, Any], opened: dict[str, Any], reason: str
) -> None:
    """A ``not`` or ``oneOf`` over a decoded ``integer`` hears its 3.0 narrowing."""
    # Kept as is, 3.0's ``integer`` would turn ``2.0`` away inside the wrapper,
    # so the document would take the ``2.0`` the schema rejects.
    schema = probatio.from_openapi(document)

    assert not _accepts(schema, 2.0)
    assert to_openapi(schema) == opened
    with pytest.raises(probatio.SchemaError, match=reason):
        to_openapi(schema, strict=True)


@pytest.mark.parametrize(
    "document",
    [
        pytest.param({"not": {"type": "integer"}}, id="not"),
        pytest.param({"oneOf": [{"type": "integer"}, {"type": "number"}]}, id="one_of"),
    ],
)
def test_a_decoded_integer_under_a_negation_stays_on_3_1(
    document: dict[str, Any],
) -> None:
    """3.1's ``integer`` takes ``2.0``, so the wrapper renders exactly."""
    schema = probatio.from_openapi(document)
    rendered = to_openapi(schema, openapi_version="3.1.0", strict=True)

    assert rendered == document
    assert not _validates(rendered, "3.1.0", 2.0)


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(probatio.Literal(0), id="literal"),
        pytest.param(_Switch, id="enum_type"),
    ],
)
def test_every_equality_rendering_keeps_an_exactly_one_out(validator: Any) -> None:
    """Each validator that compares with ``==`` turns an exactly-one into ``anyOf``."""
    schema = Schema(probatio.SomeOf([validator, bool], min_valid=1, max_valid=1))

    assert "oneOf" not in to_openapi(schema)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_unique_without_items_is_reported(version: str) -> None:
    """``Unique`` counts ``1`` and ``true`` as one item, which ``uniqueItems`` does not."""
    schema = Schema(probatio.Unique())
    document = to_openapi(schema, openapi_version=version)

    assert not _accepts(schema, [1, True])
    assert _validates(document, version, [1, True])
    with pytest.raises(probatio.SchemaError, match="item comparison of a Unique"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            probatio.All(probatio.Unique(), probatio.Length(min=1)), id="no_items"
        ),
        pytest.param(
            probatio.All([probatio.Any(int, bool)], probatio.Unique()), id="mixed"
        ),
        pytest.param(
            probatio.All(
                probatio.Unique(), probatio.Any(int, str), probatio.Any(str, bool)
            ),
            id="conflict",
        ),
    ],
)
def test_unique_in_an_all_over_items_that_may_mix_is_reported(
    schema: Any, version: str
) -> None:
    """Only items of one scalar type rule out what a Python set sees differently."""
    with pytest.raises(probatio.SchemaError, match="item comparison of a Unique"):
        to_openapi(Schema(schema), openapi_version=version, strict=True)


class _UnhashableInt(int):
    """An int with the builtin equality and no hash."""

    __hash__ = None  # type: ignore[assignment]


class _FalsyInt(int):
    """An int whose truth disagrees with its value."""

    def __bool__(self) -> bool:
        return False


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "members",
    [
        pytest.param([1, True], id="one_and_true"),
        pytest.param([0, False, 1, True], id="both_pairs"),
    ],
)
def test_exactly_one_over_an_in_that_lists_its_twins_stays_one_of(
    members: list[Any], version: str
) -> None:
    """``true`` matches both branches in JSON too, so ``oneOf`` stays exact."""
    schema = Schema(
        probatio.SomeOf([probatio.In(members), bool], min_valid=1, max_valid=1)
    )
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert list(document) == ["oneOf"]
    assert not _accepts(schema, True)
    assert not _validates(document, version, True)


class _Values(list[Any]):
    """A list subclass that keeps the builtin equality."""


class _Mapping(dict[str, Any]):
    """A dict subclass that keeps the builtin equality."""


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "value"),
    [
        pytest.param(probatio.Equal(_Values([1])), [True], id="list_subclass"),
        pytest.param(probatio.Equal(_Mapping(a=1)), {"a": True}, id="dict_subclass"),
    ],
)
def test_exactly_one_over_a_container_subclass_is_any_of(
    validator: Any, value: Any, version: str
) -> None:
    """A list or dict subclass compares as one, so its twins keep ``oneOf`` out."""
    other = list if isinstance(value, list) else dict
    schema = Schema(probatio.SomeOf([validator, other], min_valid=1, max_valid=1))
    document = to_openapi(schema, openapi_version=version)

    assert not _accepts(schema, value)
    assert "oneOf" not in document
    _REFERENCE_VALIDATOR[version].check_schema(document)
    with pytest.raises(probatio.SchemaError, match="exactly-one SomeOf"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_unique_after_an_item_converter_is_reported_with_a_witness(
    version: str,
) -> None:
    """``[Lower]`` renders as strings, yet makes ``"A"`` and ``"a"`` duplicates."""
    schema = Schema(probatio.All([probatio.Lower], probatio.Unique()))
    document = to_openapi(schema, openapi_version=version)

    assert not _accepts(schema, ["A", "a"])
    assert _validates(document, version, ["A", "a"])


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_unique_after_pure_checks_and_a_plain_item_type_is_exact(version: str) -> None:
    """``Length`` and ``list`` change nothing, so ``[str]`` still clears ``Unique``."""
    schema = Schema(
        probatio.All(probatio.Length(min=1), list, [str], probatio.Unique())
    )

    document = to_openapi(schema, openapi_version=version, strict=True)

    assert '"uniqueItems": true' in json.dumps(document)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("validator", "other", "value"),
    [
        pytest.param(probatio.In([Decimal(1)]), bool, True, id="decimal"),
        pytest.param(probatio.In([[Decimal(0)]]), list, [False], id="nested_decimal"),
    ],
)
def test_exactly_one_over_a_decimal_twin_is_any_of(
    validator: Any, other: type, value: Any, version: str
) -> None:
    """``Decimal("1") == True``, so a Decimal member keeps ``oneOf`` out too."""
    schema = Schema(probatio.SomeOf([validator, other], min_valid=1, max_valid=1))

    assert not _accepts(schema, value)
    assert "oneOf" not in to_openapi(schema, openapi_version=version)
    with pytest.raises(probatio.SchemaError, match="exactly-one SomeOf"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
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
    container: list[Any], expected: list[Any], rejected: list[Any], version: str
) -> None:
    """A Decimal or an int subclass gets its twin by value, not by hash or truth."""
    schema = Schema(probatio.NotIn(container))
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert document == {"not": {"enum": expected}}
    _REFERENCE_VALIDATOR[version].check_schema(document)
    for value in rejected:
        assert not _accepts(schema, value)
        assert not _validates(document, version, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            probatio.All([str], probatio.All(probatio.Unique())), id="unique_nested"
        ),
        pytest.param(
            probatio.All(probatio.All([str]), probatio.Unique()), id="items_nested"
        ),
        pytest.param(
            probatio.All([bool], probatio.All(probatio.All(probatio.Unique()))),
            id="twice_nested",
        ),
    ],
)
def test_unique_sees_items_across_a_nested_all(schema: Any, version: str) -> None:
    """A nested ``All`` is the same pipeline, so it judges ``Unique`` as the flat one."""
    document = to_openapi(Schema(schema), openapi_version=version, strict=True)

    assert document["uniqueItems"] is True


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(probatio.All(probatio.All(probatio.Unique())), id="no_items"),
        pytest.param([probatio.All(probatio.Unique())], id="no_enclosing_all"),
        pytest.param(
            probatio.All(probatio.All(probatio.Unique()), [str]),
            id="items_checked_after",
        ),
        pytest.param(
            probatio.All([probatio.Lower], probatio.Unique()), id="converting"
        ),
        pytest.param(
            probatio.All([probatio.Coerce(int)], probatio.Unique()), id="coerced"
        ),
        pytest.param(
            probatio.All([str], [probatio.Lower], probatio.Unique()),
            id="converter_between",
        ),
    ],
)
def test_unique_without_items_beside_it_is_still_reported(
    schema: Any, version: str
) -> None:
    """A ``Unique`` that no enclosing ``All`` clears keeps its report."""
    with pytest.raises(probatio.SchemaError, match="item comparison of a Unique"):
        to_openapi(Schema(schema), openapi_version=version, strict=True)


def test_a_nested_all_a_custom_serializer_claims_stays_in_place() -> None:
    """The hook is asked once about the nested ``All``, and its answer is kept."""
    inner = probatio.All(probatio.Unique())
    asked: list[Any] = []

    def hook(node: Any) -> Any:
        asked.append(node)
        return {"type": "array", "custom": True} if node is inner else UNSUPPORTED

    document = to_openapi(Schema(probatio.All([str], inner)), custom_serializer=hook)

    assert document["custom"] is True
    assert asked.count(inner) == 1


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("item", [str, int, bool])
def test_unique_over_items_of_one_scalar_type_is_exact(
    item: type, version: str
) -> None:
    """Items of one scalar JSON type never mix a boolean with a number."""
    document = to_openapi(
        Schema(probatio.All([item], probatio.Unique())),
        openapi_version=version,
        strict=True,
    )

    assert document["uniqueItems"] is True


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "widened",
    [
        pytest.param(probatio.In(["A"], fold_case=True), id="in_with_fold_case"),
        pytest.param(
            probatio.Match(re.compile("a", re.IGNORECASE)), id="match_with_flag"
        ),
    ],
)
def test_exactly_one_with_a_widened_branch_renders_as_any_of(
    widened: object, version: str
) -> None:
    """A branch that renders wider must not make ``oneOf`` reject a valid value."""
    schema = Schema(
        probatio.SomeOf([widened, probatio.In(["b"])], min_valid=1, max_valid=1)
    )
    document = to_openapi(schema, openapi_version=version)

    assert "oneOf" not in document
    assert document["anyOf"] == [
        {"type": "string"},
        {"type": "string", "enum": ["b"]},
    ]
    assert schema("b") == "b"


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_exactly_one_with_exact_branches_stays_one_of(version: str) -> None:
    """Branches that render exactly keep the exact ``oneOf``."""
    schema = Schema(
        probatio.SomeOf(
            [probatio.In(["a"]), probatio.In(["b"])], min_valid=1, max_valid=1
        )
    )
    document = to_openapi(schema, openapi_version=version)

    assert list(document) == ["oneOf"]


def _accepts(schema: Schema, value: object) -> bool:
    """Whether the probatio schema accepts the value."""
    try:
        schema(value)
    except probatio.Invalid:
        return False
    return True


def _validates(document: dict[str, Any], version: str, value: object) -> bool:
    """Whether the reference validator accepts the value against the document."""
    return _REFERENCE_VALIDATOR[version](document).is_valid(value)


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


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("value", _RENAMED_VALUES)
@pytest.mark.parametrize(
    "options",
    [{}, {"required": True}, {"default": 5}],
    ids=["optional", "required", "default"],
)
def test_an_alias_without_canonical_lets_the_canonical_name_through(
    version: str, value: object, options: dict[str, Any]
) -> None:
    """The engine drops the canonical name unvalidated, so the document accepts it."""
    schema = Schema(
        {probatio.Alias("new", "old", accept_canonical=False, **options): int}
    )
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert _validates(document, version, value) is _accepts(schema, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_required_alias_without_canonical_never_requires_the_canonical_name(
    version: str,
) -> None:
    """Only the accepted alias names can satisfy the presence rule."""
    document = to_openapi(
        Schema(
            {probatio.Alias("new", "old", accept_canonical=False, required=True): int}
        ),
        openapi_version=version,
    )

    assert document["properties"] == {"old": {"type": "integer"}, "new": {}}
    assert document["anyOf"] == [{"required": ["old"]}]
    assert "required" not in document


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("extra", [probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA])
def test_an_alias_without_canonical_under_an_open_mapping(
    version: str, extra: int
) -> None:
    """An open mapping keeps the canonical name open, not typed by the alias."""
    schema = Schema(
        {probatio.Alias("new", "old", accept_canonical=False): int}, extra=extra
    )
    document = to_openapi(schema, openapi_version=version)

    assert document["properties"]["new"] == {}
    assert _validates(document, version, {"new": "x"}) is _accepts(schema, {"new": "x"})


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_several_aliases_without_canonical_each_let_their_name_through(
    version: str,
) -> None:
    """Each alias claims its own canonical name, and a plain alias keeps its own."""
    schema = Schema(
        {
            probatio.Alias("a", "x", accept_canonical=False): int,
            probatio.Alias("b", "y", "z", accept_canonical=False): str,
            probatio.Alias("c", "w"): str,
        }
    )
    document = to_openapi(schema, openapi_version=version)

    assert document["properties"]["a"] == {}
    assert document["properties"]["b"] == {}
    assert document["properties"]["c"] == {"type": "string"}
    for value in ({"a": "q", "b": 1}, {"x": 1, "z": "s"}, {"c": 1}, {"x": "no"}):
        assert _validates(document, version, value) is _accepts(schema, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_an_alias_without_canonical_is_exact_in_nested_positions(version: str) -> None:
    """A nested mapping, a sequence element and a combinator branch agree as well."""
    alias_mapping = {probatio.Alias("new", "old", accept_canonical=False): int}
    schemas = [
        Schema({"k": alias_mapping}),
        Schema([alias_mapping]),
        Schema(probatio.All(alias_mapping, dict)),
        Schema(probatio.Maybe(alias_mapping)),
    ]
    values = [{"k": {"new": "x"}}, [{"new": "x"}], {"new": 1}, None, {"old": "x"}]

    for schema in schemas:
        document = to_openapi(schema, openapi_version=version, strict=True)
        for value in values:
            assert _validates(document, version, value) is _accepts(schema, value)


def test_an_alias_with_the_canonical_accepted_keeps_its_typed_property() -> None:
    """The default Alias accepts its canonical name, so it keeps the value schema."""
    document = to_openapi(Schema({probatio.Alias("new", "old"): int}))

    assert document["properties"] == {
        "new": {"type": "integer"},
        "old": {"type": "integer"},
    }


def test_an_alias_listing_its_canonical_name_keeps_the_typed_property() -> None:
    """An alias that names the canonical itself accepts it, so nothing is let through."""
    document = to_openapi(
        Schema({probatio.Alias("new", "new", "old", accept_canonical=False): int})
    )

    assert document["properties"]["new"] == {"type": "integer"}


_NESTED_SELF = Schema({"a": Schema({probatio.Optional("n"): [probatio.Self]})})


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_self_inside_a_nested_schema_renders_open(version: str) -> None:
    """It refers to the nested schema, so a reference to the root would be wrong."""
    document = to_openapi(_NESTED_SELF, openapi_version=version)

    assert document["properties"]["a"]["properties"]["n"] == {
        "type": "array",
        "items": {},
    }
    for value in (
        {"a": {"n": [{"n": []}]}},
        {"a": {"n": [{"a": {}}]}},
        {"a": {}},
    ):
        if _accepts(_NESTED_SELF, value):
            assert _validates(document, version, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_self_inside_a_nested_schema_is_refused_in_strict_mode(version: str) -> None:
    """Rendering it open widens, which strict mode refuses."""
    with pytest.raises(probatio.SchemaError, match="nested Schema"):
        to_openapi(_NESTED_SELF, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "schema",
    [
        Schema({"a": [Schema({probatio.Optional("n"): [probatio.Self]})]}),
        Schema(
            {
                probatio.Optional("k"): probatio.Any(
                    Schema({probatio.Optional("n"): [probatio.Self]}), int
                )
            }
        ),
        Schema({"a": Schema({"b": Schema({probatio.Optional("c"): [probatio.Self]})})}),
        Schema(
            {"k": Schema({probatio.Optional("n"): probatio.Any(probatio.Self, int)})}
        ),
        Schema(
            {
                probatio.Optional("k"): probatio.Msg(
                    {probatio.Optional("n"): [probatio.Self]}, "message"
                )
            }
        ),
        Schema(
            {
                probatio.Optional("k"): probatio.Maybe(
                    {probatio.Optional("n"): [probatio.Self]}
                )
            }
        ),
        Schema(probatio.Maybe({probatio.Optional("n"): [probatio.Self]})),
        Schema(
            {
                "k": probatio.SomeOf(
                    [Schema({probatio.Optional("n"): [probatio.Self]}), str], 1, 1
                )
            }
        ),
    ],
    ids=[
        "sequence",
        "any",
        "two_levels",
        "any_inside_nested",
        "nested_msg",
        "nested_maybe",
        "root_maybe",
        "some_of",
    ],
)
def test_a_self_that_is_not_the_root_is_refused_wherever_it_sits(
    version: str, schema: Schema
) -> None:
    """Every route to a nested scope renders its Self open, and strict mode says so."""
    assert "$ref" not in json.dumps(to_openapi(schema, openapi_version=version))

    with pytest.raises(probatio.SchemaError, match="nested Schema"):
        to_openapi(schema, openapi_version=version, strict=True)


def test_a_self_in_an_exact_sequence_position_renders_open_on_3_1() -> None:
    """Each position is a schema of its own, so a Self there is not the root."""
    schema = Schema(probatio.ExactSequence([{probatio.Optional("n"): [probatio.Self]}]))

    assert "$ref" not in json.dumps(to_openapi(schema, openapi_version="3.1.0"))
    with pytest.raises(probatio.SchemaError, match="nested Schema"):
        to_openapi(schema, openapi_version="3.1.0", strict=True)


def test_a_nested_self_forces_an_exactly_one_some_of_to_any_of() -> None:
    """The open branch could match a second branch, so ``oneOf`` would reject valid input."""
    schema = Schema(
        {
            "k": probatio.SomeOf(
                [Schema({probatio.Optional("n"): [probatio.Self]}), {"z": str}], 1, 1
            )
        }
    )

    assert "anyOf" in to_openapi(schema)["properties"]["k"]


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "schema",
    [
        Schema({"value": int, probatio.Optional("children"): [probatio.Self]}),
        Schema(Schema({"value": int, probatio.Optional("children"): [probatio.Self]})),
        Schema(
            probatio.Msg(
                {"value": int, probatio.Optional("children"): [probatio.Self]},
                "message",
            )
        ),
        Schema(
            probatio.All(
                {"value": int, probatio.Optional("children"): [probatio.Self]}, dict
            )
        ),
        Schema(
            probatio.Any(
                {"value": int, probatio.Optional("children"): [probatio.Self]}, str
            )
        ),
        {"value": int, probatio.Optional("children"): [probatio.Self]},
    ],
    ids=["schema", "wrapped", "msg", "all", "any", "raw_dict"],
)
def test_a_self_that_is_the_root_keeps_its_reference(
    version: str, schema: object
) -> None:
    """These all refer to the document root, so ``$ref: "#"`` stays, strict included."""
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert '"$ref": "#"' in json.dumps(document)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_an_empty_exact_sequence_is_a_valid_document(version: str) -> None:
    """``prefixItems`` must hold a schema, so the empty sequence says it with the length."""
    schema = Schema(ExactSequence([]))
    document = to_openapi(schema, strict=True, openapi_version=version)

    _REFERENCE_VALIDATOR[version].check_schema(document)
    assert document["minItems"] == document["maxItems"] == 0
    assert "prefixItems" not in document
    for value in ([], [1], [[]], {}, None):
        assert _validates(document, version, value) is _accepts(schema, value)


def test_a_non_empty_exact_sequence_keeps_its_positions_on_3_1() -> None:
    """Only the empty sequence changes; each position still renders."""
    assert to_openapi(Schema(ExactSequence([int])), openapi_version="3.1.0") == {
        "type": "array",
        "prefixItems": [{"type": "integer"}],
        "items": False,
        "minItems": 1,
        "maxItems": 1,
    }


def test_alias_that_lists_its_canonical_wrapped_in_a_marker_keeps_it_typed() -> None:
    """An alias name wrapped in a marker is read by its key, as the engine reads it."""
    schema = Schema(
        {
            probatio.Alias(
                "new", probatio.Optional("new"), "old", accept_canonical=False
            ): int
        }
    )

    assert schema({"new": 1}) == {"new": 1}
    document = to_openapi(schema, strict=True)

    assert document["properties"]["new"] == {"type": "integer"}


_NULLABLE_PARTS = {
    "maybe_str": lambda: probatio.Maybe(str),
    "in_with_none": lambda: probatio.In(["a", None]),
    "in_without_none": lambda: probatio.In(["a", "b"]),
    "any_none_str": lambda: probatio.Any(None, str),
    "any_str_int": lambda: probatio.Any(str, int),
    "maybe_any": lambda: probatio.Maybe(probatio.Any(str, int)),
    "none": lambda: None,
    "length": lambda: probatio.Length(max=3),
    "str": lambda: str,
}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "names",
    [
        pytest.param(pair, id="+".join(pair))
        for pair in itertools.permutations(_NULLABLE_PARTS, 2)
    ],
)
def test_all_of_nullable_parts_agrees_with_the_validator(
    names: tuple[str, str], version: str
) -> None:
    """An ``All`` over parts that take null accepts and rejects what the schema does."""
    schema = Schema(probatio.All(*(_NULLABLE_PARTS[name]() for name in names)))
    document = to_openapi(schema, openapi_version=version)

    _REFERENCE_VALIDATOR[version].check_schema(document)
    for value in (None, "a", "b", "abcd", 1, 1.5, []):
        assert _validates(document, version, value) is _accepts(schema, value), value


def test_all_keeps_a_nullable_part_apart_from_its_siblings() -> None:
    """A part that takes null is not merged into a sibling that shuts null out."""
    schema = Schema(probatio.All(probatio.Maybe(str), probatio.In(["a", None])))

    assert to_openapi(schema, openapi_version="3.1.0") == {
        "allOf": [
            {"anyOf": [{"type": "null"}, {"type": "string"}]},
            {"type": ["string", "null"], "enum": ["a", None]},
        ]
    }
    assert to_openapi(schema) == {
        "allOf": [
            {"type": "string", "nullable": True},
            {"type": "string", "enum": ["a", None], "nullable": True},
        ]
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_all_of_one_nullable_part_stays_merged(version: str) -> None:
    """A lone nullable part has no sibling to disagree with, so no ``allOf``."""
    document = to_openapi(
        Schema(probatio.All(probatio.In(["a", None]))), openapi_version=version
    )

    assert "allOf" not in document


@pytest.mark.parametrize(
    ("part", "expected"),
    [
        pytest.param(
            lambda: probatio.Maybe(probatio.In(["a"])),
            {"type": "string", "enum": ["a"]},
            id="maybe_in",
        ),
        pytest.param(
            lambda: probatio.In(["a", None]),
            {"type": "string", "enum": ["a"]},
            id="in_with_none",
        ),
        pytest.param(
            lambda: probatio.In([None]), {"not": {}, "type": "string"}, id="null_alone"
        ),
        pytest.param(lambda: None, {"not": {}, "type": "string"}, id="none"),
    ],
)
def test_a_sibling_that_shuts_null_out_merges_a_nullable_part(
    part: Any, expected: dict[str, Any]
) -> None:
    """A typed sibling decides null for the ``All``, so a nullable part merges on 3.0."""
    schema = Schema(probatio.All(part(), str))
    document = to_openapi(schema)

    assert document == expected
    for value in (None, "a", "b", {}):
        assert _validates(document, "3.0", value) is _accepts(schema, value), value


def test_a_serializer_answer_shaped_like_the_null_spelling_keeps_its_objects() -> None:
    """A nullable object from a serializer is not mistaken for the 3.0 null spelling."""

    def serializer(node: Any) -> Any:
        if isinstance(node, probatio.Maybe):
            return {"type": "object", "nullable": True, "description": "Must be null"}
        return UNSUPPORTED

    schema = Schema(probatio.All(probatio.Maybe(dict), dict))
    document = to_openapi(schema, custom_serializer=serializer)

    assert _accepts(schema, {})
    assert _validates(document, "3.0", {})


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_nullable_object_beside_a_string_still_takes_nothing(version: str) -> None:
    """A nullable object keeps its own branch, so its object still clashes with a string."""
    schema = Schema(probatio.All(probatio.Maybe(dict), str))
    document = to_openapi(schema, openapi_version=version)

    for value in (None, "a", {}, 1):
        assert not _accepts(schema, value), value
        assert not _validates(document, version, value), value


def test_a_decoded_nullable_enum_comes_back_as_it_went_in_on_3_0() -> None:
    """A nullable enum read back in renders the same 3.0 document every trip."""
    document = to_openapi(probatio.from_openapi({"enum": [1, None]}))

    assert document == {"type": "integer", "enum": [1, None], "nullable": True}
    assert to_openapi(probatio.from_openapi(document)) == document


_NULLABLE_ENUM_DOCUMENTS = [
    {"enum": [1, None]},
    {"enum": ["x", None]},
    {"enum": [1, "a", None]},
    {"enum": [None]},
    {"enum": [True, None]},
    {"enum": [1.5, None]},
    {"const": None},
    {"const": "x", "nullable": True},
    {"type": "integer", "enum": [1], "nullable": True},
    {"type": "number", "enum": [1, None], "nullable": True},
    {"type": "string", "enum": ["x", None], "nullable": True},
    {"anyOf": [{"type": "null"}, {"const": "x"}]},
    {"anyOf": [{"enum": [None], "nullable": True}, {"enum": [1, "a"]}]},
    {"type": "array", "items": {"enum": [1, None]}},
    {"type": "object", "properties": {"a": {"enum": ["a", None]}}},
    {"type": "object", "additionalProperties": {"enum": [0, None], "nullable": True}},
]


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(document, id=json.dumps(document))
        for document in _NULLABLE_ENUM_DOCUMENTS
    ],
)
def test_nullable_enums_reach_a_fixed_point_on_3_0(document: dict[str, Any]) -> None:
    """A nullable enum or const settles within two 3.0 trips and stays put after."""
    trips = [document]
    for _ in range(4):
        trips.append(to_openapi(probatio.from_openapi(trips[-1])))

    assert trips[2] == trips[3] == trips[4]

    # Settling must not cost a value: each trip still takes what the input took.
    schema = probatio.from_openapi(document)
    for value in (None, 0, 1, 1.5, True, "a", "x", {}, [], [1], [None], {"a": None}):
        if _accepts(schema, value):
            for trip in trips[1:]:
                assert _validates(trip, "3.0", value), (trip, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_length_under_all_of_is_typed_per_sized_type(version: str) -> None:
    """Parts that cannot merge leave a ``Length`` its own typed branches."""
    schema = Schema(probatio.All([int], probatio.Length(max=1), probatio.Length(max=3)))
    document = to_openapi(schema, openapi_version=version)

    # OpenAPI 3.0 wants ``items`` beside every ``type: array``.
    array_branch = {"type": "array", "maxItems": 1}
    if version == "3.0":
        array_branch["items"] = {}
    assert array_branch in document["allOf"][1]["anyOf"]
    for value in ([], [1], [1, 2], [1, 2, 3, 4], "ab"):
        assert _validates(document, version, value) is _accepts(schema, value), value


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "wrap",
    [
        pytest.param(probatio.Maybe, id="maybe"),
        pytest.param(lambda inner: probatio.Any(None, inner), id="any_with_none"),
    ],
)
@pytest.mark.parametrize(
    "inner",
    [
        pytest.param(
            lambda: probatio.All(probatio.Maybe(str), probatio.Length(max=3)),
            id="nullable_part",
        ),
        pytest.param(
            lambda: probatio.All(probatio.In(["a"]), probatio.In(["a", "b"])),
            id="conflicting_parts",
        ),
    ],
)
def test_a_nullable_all_of_offers_null_as_an_alternative(
    inner: Any, wrap: Any, version: str
) -> None:
    """Null beside an ``allOf`` is a branch of its own, not one more conjunct."""
    schema = Schema(wrap(inner()))
    document = to_openapi(schema, openapi_version=version)

    _REFERENCE_VALIDATOR[version].check_schema(document)
    for value in (None, "a", "b", "abcd", 1):
        assert _validates(document, version, value) is _accepts(schema, value), value


def test_a_custom_length_rendering_is_left_alone_under_all_of() -> None:
    """A ``custom_serializer`` answer for a ``Length`` is not expanded into branches."""

    def custom(node: object) -> object:
        """Render a ``Length`` as a bare string bound, and nothing else."""
        if isinstance(node, probatio.Length):
            return {"maxLength": node.max}
        return probatio.codecs.UNSUPPORTED

    schema = Schema(probatio.All([int], probatio.Length(max=1), probatio.Length(max=3)))
    document = to_openapi(schema, custom_serializer=custom)

    assert document["allOf"][1:] == [{"maxLength": 1}, {"maxLength": 3}]


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda inner: probatio.SomeOf([inner, dict], min_valid=1, max_valid=1),
            id="beside_a_dict",
        ),
        pytest.param(
            lambda inner: probatio.SomeOf([inner, None], min_valid=1, max_valid=1),
            id="beside_none",
        ),
        pytest.param(
            lambda inner: probatio.Maybe(
                probatio.SomeOf([inner, int], min_valid=1, max_valid=1)
            ),
            id="nullable_exactly_one",
        ),
    ],
)
def test_exactly_one_never_rejects_what_a_null_branch_let_in(
    build: Any, version: str
) -> None:
    """An exactly-one ``SomeOf`` stays honest when admitting null widens a branch."""
    inner = probatio.Maybe(probatio.All(probatio.Maybe(str), probatio.Length(max=3)))
    schema = Schema(build(inner))
    document = to_openapi(schema, openapi_version=version)

    _REFERENCE_VALIDATOR[version].check_schema(document)
    for value in (None, "a", "abcd", 1, {}, {"k": 1}, []):
        if _accepts(schema, value):
            assert _validates(document, version, value), value


@pytest.mark.parametrize("order", ["custom_first", "built_in_first"])
def test_a_custom_and_a_built_in_length_are_not_one_part(order: str) -> None:
    """A built-in ``Length`` survives beside a custom answer of the same shape."""
    overridden = probatio.Length(max=1)
    built_in = probatio.Length(max=1)

    def custom(node: object) -> object:
        """Render one particular ``Length`` as a bare string bound."""
        return {"maxLength": 1} if node is overridden else UNSUPPORTED

    lengths = (
        (overridden, built_in) if order == "custom_first" else (built_in, overridden)
    )
    schema = Schema(probatio.All(probatio.Maybe([int]), *lengths))
    document = to_openapi(schema, custom_serializer=custom)

    assert {"maxLength": 1} in document["allOf"]
    assert not _validates(document, "3.0", [1, 2])


@pytest.mark.parametrize(
    "wrap",
    [
        pytest.param(lambda inner: inner, id="bare"),
        pytest.param(probatio.Maybe, id="nullable"),
    ],
)
def test_a_relaxed_one_of_keeps_apart_from_an_any_of_beside_it(wrap: Any) -> None:
    """A ``oneOf`` relaxed by a null branch does not swallow a sibling ``anyOf``."""
    nullable = probatio.Maybe(probatio.All(probatio.In(["a"]), probatio.In(["a", "b"])))
    schema = Schema(
        wrap(
            probatio.All(
                probatio.Any(str, dict),
                probatio.SomeOf([nullable, dict], min_valid=1, max_valid=1),
            )
        )
    )
    document = to_openapi(schema)

    assert "oneOf" not in json.dumps(document)
    for value in ("a", "b", {}, {"k": 1}, 1, None):
        if _accepts(schema, value):
            assert _validates(document, "3.0", value), value


def test_a_property_named_like_a_keyword_keeps_its_name() -> None:
    """Resolving null inside a property called ``oneOf`` does not rename it."""
    schema = Schema({"oneOf": probatio.Maybe(probatio.Any(str, int))})
    document = to_openapi(schema)

    assert list(document["properties"]) == ["oneOf"]
    for value in ({"oneOf": "a"}, {"oneOf": None}, {"oneOf": 1.5}, {"anyOf": "a"}):
        assert _validates(document, "3.0", value) is _accepts(schema, value), value


def test_a_nullable_property_leaves_a_presence_rule_beside_it_exact() -> None:
    """A widening inside one property does not relax an unrelated ``oneOf``."""
    schema = Schema(
        probatio.All(
            probatio.ExactlyOne("a", "b"),
            {
                probatio.Optional("a"): int,
                probatio.Optional("b"): int,
                probatio.Optional("x"): probatio.Maybe(probatio.Any(str, int)),
            },
        )
    )
    document = to_openapi(schema)

    assert "oneOf" in json.dumps(document)
    for value in (
        {"a": 1},
        {"b": 1},
        {"a": 1, "b": 2},
        {"x": None},
        {"a": 1, "x": None},
    ):
        assert _validates(document, "3.0", value) is _accepts(schema, value), value


def test_a_union_with_null_keeps_the_annotations_on_the_property() -> None:
    """A description, a default and ``writeOnly`` stay where a reader looks for them."""
    conflicting = probatio.Maybe(
        probatio.All(probatio.In(["a"]), probatio.In(["a", "b"]))
    )
    schema = Schema(
        {
            probatio.Optional(
                "name", description="the name", default=None
            ): conflicting,
            probatio.Secret("token"): conflicting,
        }
    )
    properties = to_openapi(schema)["properties"]

    assert properties["name"]["description"] == "the name"
    assert properties["name"]["default"] is None
    assert properties["token"]["writeOnly"] is True
    assert "description" not in properties["name"]["anyOf"][0]
    assert "writeOnly" not in properties["token"]["anyOf"][0]


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        pytest.param(probatio.Any("c", "a", "b"), ["c", "a", "b"], id="literals"),
        pytest.param(
            probatio.Any(probatio.In(["x", "y"]), probatio.In(["z", "x"])),
            ["x", "y", "z"],
            id="merged_enums",
        ),
        pytest.param(
            probatio.Any(probatio.In([3, 1]), probatio.In([2, 3])),
            [3, 1, 2],
            id="merged_integers",
        ),
    ],
)
def test_merged_enum_members_keep_declaration_order(
    schema: object, expected: list[object], version: str
) -> None:
    """Enums merged from an ``Any`` list their members in the order they were given."""
    document = to_openapi(Schema(schema), openapi_version=version)

    assert document["enum"] == expected


def test_merged_enum_order_does_not_depend_on_the_hash_seed() -> None:
    """The same schema gives the same document in processes with different seeds."""
    program = (
        "import json; from probatio import Any, In, Schema, to_openapi; "
        "schema = Schema({'a': Any('zeta', 'alpha', 'mu', 'beta'), "
        "'b': Any(In(['one', 'two']), In(['three']), None)}); "
        "print(json.dumps(to_openapi(schema)))"
    )

    documents = {
        subprocess.run(  # noqa: S603 - a fixed program run by this interpreter
            [sys.executable, "-c", program],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3", "4")
    }

    assert len(documents) == 1


# The wrappers the engine hands an enclosing extra-key policy on through, each
# holding a mapping that policy reaches. The exactly-one ``SomeOf`` pairs the
# mapping with a scalar branch, so its ``oneOf`` has only one branch to match,
# and puts the mapping last: under ``REMOVE_EXTRA`` a branch after it would see
# the value with its keys dropped, which no count over the input describes.
# The ``Any`` in a ``Maybe`` has the mapping as its only branch: beside a second
# one, OpenAPI 3.0 spells the null as an object branch, which takes any object.
_POLICY_INHERITING = {
    "dict value": {"x": int},
    "list": [{"x": int}],
    "Any": probatio.Any({"x": int}, str),
    "All": probatio.All({"x": int}),
    "Union": probatio.Union({"x": int}, str),
    "Switch": probatio.Switch({"x": int}),
    "SomeOf at least one": probatio.SomeOf([{"x": int}, str], min_valid=1),
    "SomeOf exactly one": probatio.SomeOf([str, {"x": int}], min_valid=1, max_valid=1),
    "Maybe": probatio.Maybe({"x": int}),
    "Maybe in Any": probatio.Any(probatio.Maybe({"x": int}), str),
    "Any in Maybe": probatio.Maybe(probatio.Any({"x": int})),
    "Any in All": probatio.All(probatio.Any({"x": int})),
    "list in Maybe": probatio.Maybe([{"x": int}]),
    "Maybe in a list": [probatio.Maybe({"x": int})],
    "two levels deep": {"a": {"b": probatio.Maybe({"x": int})}},
    "Remove key in Maybe": probatio.Maybe({"x": int, probatio.Remove("r"): int}),
    "str key in Maybe": probatio.Maybe({"x": int, str: int}),
    "Extra key in Maybe": probatio.Maybe({"x": int, probatio.Extra: int}),
}

# The wrappers that compile their contents under their own policy, so a mapping
# inside one stays closed whatever the enclosing schema says. ``ExactSequence``
# is one too, but OpenAPI 3.0 cannot spell its positions, so it is left out here.
_POLICY_BOUNDARIES = {
    "Schema in Maybe": probatio.Maybe(Schema({"x": int})),
    "Schema in Any": probatio.Any(Schema({"x": int}), str),
    "Msg": probatio.Msg({"x": int}, "bad"),
    "Msg in Maybe": probatio.Maybe(probatio.Msg({"x": int}, "bad")),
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


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "extra", [probatio.PREVENT_EXTRA, probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA]
)
@pytest.mark.parametrize(
    "wrapped",
    [*_POLICY_INHERITING.values(), *_POLICY_BOUNDARIES.values()],
    ids=[*_POLICY_INHERITING, *_POLICY_BOUNDARIES],
)
def test_a_nested_mapping_follows_the_extra_policy_the_engine_hands_it(
    wrapped: object, extra: int, version: str
) -> None:
    """The document accepts exactly what the schema accepts, without widening."""
    schema = Schema({"k": wrapped}, extra=extra)
    document = to_openapi(schema, openapi_version=version, strict=True)

    for value in _POLICY_VALUES:
        data = {"k": value}
        assert _validates(document, version, data) is _accepts(schema, data)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("extra", [probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA])
@pytest.mark.parametrize(
    "wrapped", _POLICY_INHERITING.values(), ids=list(_POLICY_INHERITING)
)
def test_an_open_policy_opens_the_mapping_inside_a_wrapper(
    wrapped: object, extra: int, version: str
) -> None:
    """An extra key the engine accepts in the nested mapping, the document accepts."""
    schema = Schema({"k": wrapped}, extra=extra)
    document = to_openapi(schema, openapi_version=version)
    extra_key = {"x": 1, "y": 2}

    data = [
        {"k": shaped}
        for shaped in (extra_key, [extra_key], {"a": {"b": extra_key}})
        if _accepts(schema, {"k": shaped})
    ]

    assert data
    assert all(_validates(document, version, value) for value in data)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("extra", [probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA])
@pytest.mark.parametrize(
    "wrapped", _POLICY_BOUNDARIES.values(), ids=list(_POLICY_BOUNDARIES)
)
def test_a_wrapper_with_its_own_policy_keeps_its_mapping_closed(
    wrapped: object, extra: int, version: str
) -> None:
    """The mapping rejects the extra key the open schema around the wrapper allows."""
    schema = Schema({"k": wrapped}, extra=extra)
    document = to_openapi(schema, openapi_version=version)

    assert not _accepts(schema, {"k": {"x": 1, "y": 2}})
    assert not _validates(document, version, {"k": {"x": 1, "y": 2}})


@pytest.mark.parametrize("extra", [probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA])
def test_an_open_policy_renders_a_nested_mapping_like_the_top_level(
    extra: int,
) -> None:
    """A nested mapping takes the shape the top level takes under the same policy."""
    top_level = to_openapi(Schema({"x": int}, extra=extra))
    document = to_openapi(Schema({"k": {"x": int}, "l": [{"x": int}]}, extra=extra))

    assert document["properties"]["k"] == top_level
    assert document["properties"]["l"]["items"] == top_level


@pytest.mark.parametrize("extra", [probatio.ALLOW_EXTRA, probatio.REMOVE_EXTRA])
@pytest.mark.parametrize(
    ("sequence", "as_list"),
    [
        (({"x": int},), [{"x": int}]),
        ({probatio.Maybe({"x": int})}, [probatio.Maybe({"x": int})]),
    ],
    ids=["tuple", "set"],
)
def test_a_tuple_or_set_hands_the_policy_on_like_a_list(
    sequence: object, as_list: object, extra: int
) -> None:
    """A tuple and a set render their items the way a list does, policy included."""
    rendered = to_openapi(Schema({"k": sequence}, extra=extra))
    expected = to_openapi(Schema({"k": as_list}, extra=extra))

    assert rendered["properties"]["k"]["items"] == expected["properties"]["k"]["items"]


def test_a_partial_variable_key_in_an_open_maybe_is_a_widening() -> None:
    """The open policy reaches the mapping in the Maybe, and strict refuses the loss."""
    schema = Schema(
        {"k": probatio.Maybe({"x": int, int: int})}, extra=probatio.ALLOW_EXTRA
    )

    with pytest.raises(probatio.SchemaError, match="partial variable key"):
        to_openapi(schema, strict=True)


def _drops_under_remove(mapping: object) -> Schema:
    """Wrap a mapping in a schema of its own that drops undeclared keys."""
    return Schema(mapping, extra=probatio.REMOVE_EXTRA)


# Pipelines whose later parts validate the value an earlier part returned with
# keys dropped, each with the policy it runs under and values to try. One entry
# per way a part can reach a mapping that drops keys.
_DROPPED_KEYS_PIPELINES = {
    "SomeOf exactly one": (
        probatio.SomeOf([{"x": int}, {"y": int}], min_valid=1, max_valid=1),
        probatio.REMOVE_EXTRA,
        [{"x": 1, "y": "bad"}, {"x": 1}, {"y": 1}, {"x": 1, "y": 2}, {}],
    ),
    "SomeOf every branch": (
        probatio.SomeOf([{"x": int}, {"x": int, "y": str}], min_valid=2, max_valid=2),
        probatio.REMOVE_EXTRA,
        [{"x": 1, "y": 5}, {"x": 1}, {"x": "bad", "y": "s"}],
    ),
    "All with a required key after": (
        probatio.All({"x": int}, {probatio.Required("y"): int}),
        probatio.REMOVE_EXTRA,
        [{"x": 1, "y": 2}, {"y": 2}, {"x": 1}],
    ),
    "All with a typed key after": (
        probatio.All({"x": int}, {"y": int}),
        probatio.REMOVE_EXTRA,
        [{"x": 1, "y": "bad"}, {"x": "bad"}, {"x": 1}],
    ),
    "nested Schema": (
        probatio.All(_drops_under_remove({"x": int}), {"x": int}),
        probatio.PREVENT_EXTRA,
        [{"x": 1, "y": 2}, {"x": "bad"}, {"x": 1}],
    ),
}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("wrapped", "extra", "values"),
    _DROPPED_KEYS_PIPELINES.values(),
    ids=list(_DROPPED_KEYS_PIPELINES),
)
def test_a_part_after_dropped_keys_is_never_narrower(
    wrapped: object, extra: int, values: list[object], version: str
) -> None:
    """The document accepts every value the pipeline does, and strict refuses it."""
    schema = Schema(wrapped, extra=extra)
    document = to_openapi(schema, openapi_version=version)

    for value in values:
        if _accepts(schema, value):
            assert _validates(document, version, value)

    with pytest.raises(probatio.SchemaError, match="drops keys"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("wrapped", "extra"),
    [
        (probatio.All(dict, {"x": int}), probatio.REMOVE_EXTRA),
        (
            probatio.SomeOf([str, {"x": int}], min_valid=1, max_valid=1),
            probatio.REMOVE_EXTRA,
        ),
        (probatio.SomeOf([{"x": int}, {"y": int}], min_valid=1), probatio.REMOVE_EXTRA),
        (probatio.All({"x": int}, {"y": int}), probatio.ALLOW_EXTRA),
        (
            probatio.SomeOf([{"x": int}, {"y": int}], min_valid=1, max_valid=1),
            probatio.ALLOW_EXTRA,
        ),
    ],
    ids=[
        "All with the mapping last",
        "SomeOf with the mapping last",
        "SomeOf at least one",
        "All under ALLOW_EXTRA",
        "SomeOf under ALLOW_EXTRA",
    ],
)
def test_a_pipeline_that_sees_the_input_stays_exact(
    wrapped: object, extra: int, version: str
) -> None:
    """Without a part after dropped keys, the document is exact and strict allows it."""
    schema = Schema(wrapped, extra=extra)
    document = to_openapi(schema, openapi_version=version, strict=True)

    for value in ({"x": 1}, {"x": 1, "y": 2}, {"x": 1, "y": "s"}, {"y": 1}, {}, 1):
        assert _validates(document, version, value) is _accepts(schema, value)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "catch_all",
    [
        probatio.Extra,
        str,
        object,
        probatio.Optional(str),
        probatio.Optional(probatio.Extra),
    ],
    ids=["Extra", "str", "object", "Optional(str)", "Optional(Extra)"],
)
def test_a_mapping_that_catches_every_key_drops_none(
    catch_all: object, version: str
) -> None:
    """With a catch-all key REMOVE_EXTRA has nothing to drop, so a later part is exact."""
    schema = Schema(
        probatio.All({catch_all: int}, probatio.Length(min=1)),
        extra=probatio.REMOVE_EXTRA,
    )
    document = to_openapi(schema, openapi_version=version, strict=True)

    for value in ({"x": 1}, {"x": 1, "y": 2}, {"x": "s"}, {}, 1):
        assert _validates(document, version, value) is _accepts(schema, value)


def _unhinted(value: object) -> object:
    """Pass the value through; with no type hint it has no OpenAPI form."""
    return value


_FORBIDDEN_MAPPINGS = {
    "literal": (
        {probatio.Forbidden("a"): object, "b": int},
        probatio.PREVENT_EXTRA,
    ),
    "literal under ALLOW_EXTRA": (
        {probatio.Forbidden("a"): object, "b": int},
        probatio.ALLOW_EXTRA,
    ),
    "literal with a value schema": (
        {probatio.Forbidden("a"): int, "b": int},
        probatio.PREVENT_EXTRA,
    ),
    "literal with a message": (
        {probatio.Forbidden("a", msg="not here"): object, "b": int},
        probatio.ALLOW_EXTRA,
    ),
    "literal with an unrenderable value": (
        {probatio.Forbidden("a"): _unhinted, "b": int},
        probatio.PREVENT_EXTRA,
    ),
    "type key": (
        {probatio.Forbidden(str): object, "b": int},
        probatio.PREVENT_EXTRA,
    ),
    "type key under ALLOW_EXTRA": (
        {probatio.Forbidden(str): object, "b": int},
        probatio.ALLOW_EXTRA,
    ),
    "type key under REMOVE_EXTRA": (
        {probatio.Forbidden(str): object, "b": int},
        probatio.REMOVE_EXTRA,
    ),
    "key matching no JSON name": (
        {probatio.Forbidden(int): object, "b": int},
        probatio.PREVENT_EXTRA,
    ),
    "Any of names": (
        {probatio.Forbidden(probatio.Any("a", "c")): object, "b": int},
        probatio.PREVENT_EXTRA,
    ),
    "Any of names under ALLOW_EXTRA": (
        {probatio.Forbidden(probatio.Any("a", "c")): object, "b": int},
        probatio.ALLOW_EXTRA,
    ),
    "Any of names beside a literal": (
        {probatio.Forbidden(probatio.Any("a", "c")): object, "a": int},
        probatio.PREVENT_EXTRA,
    ),
    "Any of names after a literal": (
        {"a": int, probatio.Forbidden(probatio.Any("a", "c")): object},
        probatio.PREVENT_EXTRA,
    ),
    "beside a removed key": (
        {probatio.Forbidden(str): object, probatio.Remove("b"): int},
        probatio.ALLOW_EXTRA,
    ),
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


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
@pytest.mark.parametrize(
    ("mapping", "extra"), _FORBIDDEN_MAPPINGS.values(), ids=list(_FORBIDDEN_MAPPINGS)
)
def test_a_forbidden_key_is_rejected_by_the_document(
    mapping: dict[Any, Any], extra: int, version: str, *, required: bool
) -> None:
    """The document rejects an input carrying a forbidden key, and only that."""
    schema = Schema(mapping, extra=extra, required=required)
    document = to_openapi(schema, openapi_version=version, strict=True)

    for value in _FORBIDDEN_VALUES:
        assert _validates(document, version, value) is _accepts(schema, value), value


@pytest.mark.parametrize(
    ("version", "nothing"), [("3.0", {"not": {}}), ("3.1.0", False)]
)
def test_a_forbidden_key_renders_the_schema_nothing_satisfies(
    version: str, nothing: object
) -> None:
    """A forbidden name takes ``false`` on 3.1 and its 3.0 spelling, ``not: {}``."""
    schema = Schema({probatio.Forbidden("a"): object, "b": int})

    assert to_openapi(schema, openapi_version=version) == {
        "type": "object",
        "properties": {"a": nothing, "b": {"type": "integer"}},
        "additionalProperties": False,
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_forbidden_name_another_key_takes_first_stays_open(version: str) -> None:
    """A ``Remove`` is tried before a forbidden ``Any``, so its names stay open."""
    schema = Schema(
        {probatio.Forbidden(probatio.Any("a", "b")): object, probatio.Remove(str): str}
    )
    document = to_openapi(schema, openapi_version=version)

    assert _accepts(schema, {"a": "x"})
    assert _validates(document, version, {"a": "x"})
    with pytest.raises(probatio.SchemaError, match="tried for first"):
        to_openapi(schema, openapi_version=version, strict=True)


class _NumericName:
    """A key class that validates itself, matching any name that reads as a number."""

    @classmethod
    def __probatio_validate__(cls, value: object) -> int:
        """Accept a name that converts to an integer."""
        return int(str(value))


class _EveryName(probatio.Any):
    """An ``Any`` of names whose own ``__call__`` matches every name."""

    def __call__(self, value: object) -> object:
        """Match whatever it is given, whatever names it lists."""
        return value


# A ``Forbidden`` key that matches by shape beside other variable keys, each with
# the policy it runs under. The engine tries ``Remove`` keys first, then markers,
# callables, types and ``probatio.Extra`` last, so these render exactly.
_FORBIDDEN_BESIDE_SHAPE_KEYS = {
    # ``Forbidden`` compares equal to its key, so ``str`` lands on the same entry.
    "beside str": ({probatio.Forbidden(str): object, str: int}, probatio.ALLOW_EXTRA),
    "before object": (
        {probatio.Forbidden(str): object, object: int},
        probatio.PREVENT_EXTRA,
    ),
    "before object, open": (
        {probatio.Forbidden(str): object, object: int},
        probatio.ALLOW_EXTRA,
    ),
    "object before str": (
        {probatio.Forbidden(object): object, str: int},
        probatio.ALLOW_EXTRA,
    ),
    "before probatio.Extra": (
        {probatio.Forbidden(str): object, probatio.Extra: int},
        probatio.REMOVE_EXTRA,
    ),
    "before int": ({probatio.Forbidden(str): object, int: int}, probatio.ALLOW_EXTRA),
    "matching no name": (
        {probatio.Forbidden(int): object, str: int},
        probatio.ALLOW_EXTRA,
    ),
    "after a Remove": (
        {probatio.Forbidden(str): object, probatio.Remove(str): int},
        probatio.PREVENT_EXTRA,
    ),
    "after a Remove taking any value": (
        {probatio.Forbidden(str): object, probatio.Remove(str): object},
        probatio.PREVENT_EXTRA,
    ),
    "after two Remove keys": (
        {
            probatio.Remove(str): int,
            probatio.Remove(str): str,
            probatio.Forbidden(str): object,
        },
        probatio.ALLOW_EXTRA,
    ),
    "after a Remove matching no name": (
        {probatio.Forbidden(str): object, probatio.Remove(int): int},
        probatio.ALLOW_EXTRA,
    ),
    "beside a literal": (
        {probatio.Forbidden(str): object, "a": int},
        probatio.ALLOW_EXTRA,
    ),
    "probatio.Extra after str": (
        {str: int, probatio.Forbidden(probatio.Extra): object},
        probatio.PREVENT_EXTRA,
    ),
    "probatio.Extra after an optional literal": (
        {probatio.Forbidden(probatio.Extra): object, probatio.Optional("a"): int},
        probatio.ALLOW_EXTRA,
    ),
    "self-validating class on a closed mapping": (
        {probatio.Forbidden(_NumericName): object},
        probatio.PREVENT_EXTRA,
    ),
    "Any subclass on a closed mapping": (
        {probatio.Forbidden(_EveryName("a", "b")): object},
        probatio.PREVENT_EXTRA,
    ),
    "partial on a closed mapping": (
        {probatio.Forbidden(probatio.Coerce(int)): object},
        probatio.PREVENT_EXTRA,
    ),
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


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("mapping", "extra"),
    _FORBIDDEN_BESIDE_SHAPE_KEYS.values(),
    ids=list(_FORBIDDEN_BESIDE_SHAPE_KEYS),
)
def test_a_forbidden_shape_key_follows_the_matching_order(
    mapping: dict[Any, Any], extra: int, version: str
) -> None:
    """The document rejects what the forbidden key gets first, and only that."""
    schema = Schema(mapping, extra=extra)
    document = to_openapi(schema, openapi_version=version, strict=True)

    for value in _SHAPE_KEY_VALUES:
        assert _validates(document, version, value) is _accepts(schema, value), value


# What a ``Forbidden`` key that matches by shape rejects here depends on which
# names another key gets first, which no keyword can say.
_FORBIDDEN_SHAPE_KEYS_WIDENED = {
    "self-validating class on an open mapping": (
        {probatio.Forbidden(_NumericName): object},
        probatio.ALLOW_EXTRA,
    ),
    "Any subclass on an open mapping": (
        {probatio.Forbidden(_EveryName("a", "b")): object},
        probatio.ALLOW_EXTRA,
    ),
    "partial on an open mapping": (
        {probatio.Forbidden(probatio.Coerce(int)): object},
        probatio.ALLOW_EXTRA,
    ),
    "after a partial key": (
        {
            probatio.Optional(probatio.Coerce(int)): int,
            probatio.Forbidden(str): object,
        },
        probatio.PREVENT_EXTRA,
    ),
    "after a partial Remove": (
        {probatio.Remove(probatio.Coerce(int)): int, probatio.Forbidden(str): object},
        probatio.ALLOW_EXTRA,
    ),
}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("mapping", "extra"),
    _FORBIDDEN_SHAPE_KEYS_WIDENED.values(),
    ids=list(_FORBIDDEN_SHAPE_KEYS_WIDENED),
)
def test_a_forbidden_shape_key_it_cannot_place_is_refused(
    mapping: dict[Any, Any], extra: int, version: str
) -> None:
    """The document is never narrower, and strict refuses the widening."""
    schema = Schema(mapping, extra=extra)
    document = to_openapi(schema, openapi_version=version)

    for value in _SHAPE_KEY_VALUES:
        if _accepts(schema, value):
            assert _validates(document, version, value), value

    with pytest.raises(probatio.SchemaError):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "catch_all", [str, object, probatio.Extra], ids=["str", "object", "Extra"]
)
def test_a_partial_forbidden_key_leaves_the_rest_to_a_catch_all_key(
    catch_all: object, version: str
) -> None:
    """A name a partial ``Forbidden`` key does not match still reaches the key after it."""
    schema = Schema({probatio.Forbidden(probatio.Coerce(int)): object, catch_all: int})
    document = to_openapi(schema, openapi_version=version)

    for value in ({"a": 1}, {"a": "s"}, {"7": 1}, {}):
        if _accepts(schema, value):
            assert _validates(document, version, value)

    with pytest.raises(probatio.SchemaError, match="Forbidden key"):
        to_openapi(schema, openapi_version=version, strict=True)


# A name a literal key owns, or a ``Remove`` literal passes on, beside a forbidden
# ``Any`` or a ``Forbidden`` key that takes every other name.
_FORBIDDEN_BESIDE_LITERAL_OWNERS = {
    "Any of names owned by later literals": (
        {
            probatio.Forbidden(str): object,
            probatio.Forbidden(probatio.Any("a", "b")): object,
            "a": int,
            "b": int,
        },
        probatio.PREVENT_EXTRA,
    ),
    "Any of names beside markers on literals": (
        {
            probatio.Forbidden(probatio.Any("a", "b")): object,
            probatio.Optional("a"): int,
            probatio.Required("b"): str,
        },
        probatio.PREVENT_EXTRA,
    ),
    "Any of names beside a forbidden literal": (
        {
            probatio.Forbidden(probatio.Any("a", "b")): object,
            probatio.Forbidden("a"): int,
        },
        probatio.ALLOW_EXTRA,
    ),
    "Any of names rejecting what a Remove literal passes on": (
        {probatio.Forbidden(probatio.Any("a", "b")): object, probatio.Remove("a"): int},
        probatio.ALLOW_EXTRA,
    ),
    "Any of names after a Remove literal, closed": (
        {probatio.Remove("a"): int, probatio.Forbidden(probatio.Any("a", "b")): object},
        probatio.PREVENT_EXTRA,
    ),
    "Remove literal before a discarded key": (
        {
            probatio.Remove("a"): str,
            probatio.Remove(str): int,
            probatio.Forbidden(str): object,
            int: object,
        },
        probatio.PREVENT_EXTRA,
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


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("mapping", "extra"),
    _FORBIDDEN_BESIDE_LITERAL_OWNERS.values(),
    ids=list(_FORBIDDEN_BESIDE_LITERAL_OWNERS),
)
def test_a_forbidden_key_leaves_a_literal_name_to_its_owner(
    mapping: dict[Any, Any], extra: int, version: str
) -> None:
    """A literal key keeps its name, and what a ``Remove`` passes on meets the rest."""
    schema = Schema(mapping, extra=extra)
    document = to_openapi(schema, openapi_version=version, strict=True)

    for value in _LITERAL_OWNER_VALUES:
        assert _validates(document, version, value) is _accepts(schema, value), value


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_an_any_subclass_tried_first_keeps_a_removed_property_open(
    version: str,
) -> None:
    """An ``Any`` subclass may take a name it does not list, so the name is contested."""
    schema = Schema(
        {
            probatio.Remove("a"): int,
            probatio.Optional(_EveryName("b")): str,
            probatio.Forbidden(probatio.Any("a")): object,
        },
        extra=probatio.ALLOW_EXTRA,
    )
    document = to_openapi(schema, openapi_version=version)

    for value in ({"a": "x"}, {"a": 1}, {"b": "x"}, {}):
        if _accepts(schema, value):
            assert _validates(document, version, value)

    with pytest.raises(probatio.SchemaError):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
def test_an_any_subclass_with_its_own_call_is_not_a_set_of_names(
    *, strict: bool, version: str
) -> None:
    """What its ``__call__`` matches decides, so the names it lists get no property."""
    schema = Schema(
        {probatio.Remove(str): int, probatio.Optional(_EveryName("b")): str},
        extra=probatio.ALLOW_EXTRA,
    )

    # Without strict the encoder has to render; with it, refusing is an answer too.
    try:
        document = to_openapi(schema, openapi_version=version, strict=strict)
    except probatio.SchemaError:
        assert strict
        return

    for value in ({"b": 1}, {"b": "x"}, {"z": 1}, {"z": "x"}, {}):
        if _accepts(schema, value):
            assert _validates(document, version, value)


def _rendered_or_refused(schema: object, version: str, *, strict: bool) -> object:
    """Render the schema, or name the error a refusal raised."""
    try:
        return to_openapi(schema, openapi_version=version, strict=strict)
    except probatio.SchemaError as exc:
        return type(exc)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(("base", "placement"), call_overrides.CASES)
def test_a_subclass_with_its_own_call_never_renders_narrower(
    base: str, placement: str, version: str
) -> None:
    """A subclass that overrides ``__call__`` widens, and strict mode says so."""
    schema = call_overrides.PLACEMENTS[placement](
        call_overrides.build(base, call_overrides.overriding)
    )
    document = to_openapi(schema, openapi_version=version)

    for value in call_overrides.VALUES:
        if _accepts(schema, value):
            assert _validates(document, version, value), value

    # OpenAPI has no keyword for what a key matches, so a key that matches by
    # shape is never rendered, an overriding one no more than any other.
    if placement == "mapping key":
        return

    with pytest.raises(probatio.SchemaError):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
@pytest.mark.parametrize(("base", "placement"), call_overrides.CASES)
def test_a_subclass_that_keeps_its_call_renders_as_its_base(
    base: str, placement: str, version: str, *, strict: bool
) -> None:
    """A subclass that leaves ``__call__`` alone renders exactly as its base class."""
    extended = call_overrides.PLACEMENTS[placement](
        call_overrides.build(base, call_overrides.extending)
    )
    original = call_overrides.PLACEMENTS[placement](call_overrides.build(base))

    assert _rendered_or_refused(
        extended, version, strict=strict
    ) == _rendered_or_refused(original, version, strict=strict)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("placement", ["document root", "mapping value"])
@pytest.mark.parametrize("base", call_overrides.BASES)
def test_a_custom_serializer_answers_for_a_subclass_with_its_own_call(
    base: str, placement: str, version: str
) -> None:
    """The caller's rendering of an overriding subclass is used, and is no widening."""
    node = call_overrides.build(base, call_overrides.overriding)
    answer = {"description": "rendered by the caller"}

    def serializer(candidate: object) -> object:
        """Render the overriding subclass, and defer on everything else."""
        return answer if candidate is node else UNSUPPORTED

    document = to_openapi(
        call_overrides.PLACEMENTS[placement](node),
        openapi_version=version,
        strict=True,
        custom_serializer=serializer,
    )

    rendered = document if placement == "document root" else document["properties"]["k"]
    assert rendered == answer


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("name", call_overrides.PIPELINES)
def test_the_parts_after_a_subclass_with_its_own_call_are_left_out(
    name: str, version: str
) -> None:
    """What follows an override validates its unknown output, so it constrains nothing."""
    schema = call_overrides.PIPELINES[name]()
    document = to_openapi(schema, openapi_version=version)

    for value in call_overrides.VALUES:
        if _accepts(schema, value):
            assert _validates(document, version, value), value

    with pytest.raises(probatio.SchemaError, match="with its own __call__"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_custom_serializer_answer_keeps_the_parts_after_an_override(
    version: str,
) -> None:
    """The caller's rendering of an overriding part is used, and what follows renders."""
    boxed = call_overrides.boxing(probatio.Range)(min=0)
    answer = {"description": "rendered by the caller"}

    def serializer(candidate: object) -> object:
        """Render the overriding part, and defer on everything else."""
        return answer if candidate is boxed else UNSUPPORTED

    document = to_openapi(
        Schema(probatio.All(boxed, [int])),
        openapi_version=version,
        strict=True,
        custom_serializer=serializer,
    )

    assert document == {**answer, "type": "array", "items": {"type": "integer"}}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "key",
    [probatio.Required(str, default=1), probatio.Required(1, default=0)],
    ids=["a shape key", "a literal that is not a name"],
)
def test_a_required_key_with_a_default_demands_no_match(
    key: object, version: str
) -> None:
    """The engine fills a defaulted key in, so its absence is no widening."""
    schema = Schema({key: int})
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert _accepts(schema, {})
    assert _validates(document, version, {})


_VERSIONS = ["3.0", "3.1.0"]

_PETS = {
    "type": "object",
    "properties": {
        "pet": {"$ref": "#/$defs/Pet"},
        "other": {"$ref": "#/$defs/Pet"},
    },
    "$defs": {"Pet": {"type": "object", "properties": {"name": {"type": "string"}}}},
}

_TREE_COMPONENTS = {
    "schemas": {
        "Tree": {
            "type": "object",
            "properties": {
                "value": {"type": "integer"},
                "kids": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/Tree"},
                },
            },
            "required": ["value"],
        }
    }
}

_PAIR_COMPONENTS = {
    "schemas": {
        "A": {
            "type": "object",
            "properties": {"b": {"$ref": "#/components/schemas/B"}},
        },
        "B": {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/components/schemas/A"},
                "n": {"type": "integer"},
            },
        },
    }
}


def _validates_in(
    document: dict[str, Any],
    components: dict[str, Any],
    version: str,
    value: object,
) -> bool:
    """Whether the reference validator accepts the value, with the components in reach.

    The pointers are written against an OpenAPI document, so the schema stands
    in one that holds the components where they point.
    """
    validator = _REFERENCE_VALIDATOR[version]({**document, "components": components})
    validator.check_schema(validator.schema)
    return validator.is_valid(value)


def _from_component(name: str, components: dict[str, Any]) -> Schema:
    """Decode the schema that is nothing but a reference to one component."""
    return probatio.from_openapi(
        {"$ref": f"#/components/schemas/{name}"}, components=components
    )


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_decoded_ref_is_kept_in_components(version: str) -> None:
    """The target goes into the components once, under its name, and is referenced."""
    components: dict[str, Any] = {}
    document = to_openapi(
        probatio.from_json_schema(_PETS),
        components=components,
        openapi_version=version,
        strict=True,
    )

    reference = {"$ref": "#/components/schemas/Pet"}
    assert document["properties"] == {"pet": reference, "other": reference}
    assert components == {
        "schemas": {
            "Pet": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "additionalProperties": False,
            }
        }
    }
    assert _validates_in(document, components, version, {"pet": {"name": "x"}})
    assert not _validates_in(document, components, version, {"pet": {"name": 1}})


@pytest.mark.parametrize("version", _VERSIONS)
@pytest.mark.parametrize("name", ["Tree", "A"])
def test_recursive_components_round_trip_to_the_same_document(
    version: str, name: str
) -> None:
    """A tree and a mutually recursive pair come back with the same names and shape."""
    source = _TREE_COMPONENTS if name == "Tree" else _PAIR_COMPONENTS
    first: dict[str, Any] = {}
    document = to_openapi(
        _from_component(name, source), components=first, openapi_version=version
    )

    second: dict[str, Any] = {}
    again = to_openapi(
        probatio.from_openapi(document, components=first),
        components=second,
        openapi_version=version,
    )

    assert document == again == {"$ref": f"#/components/schemas/{name}"}
    assert first == second
    assert set(first["schemas"]) == set(source["schemas"])


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_decoded_tree_validates_like_its_document(version: str) -> None:
    """The reference validator and the decoded schema agree on a recursive value."""
    schema = _from_component("Tree", _TREE_COMPONENTS)
    components: dict[str, Any] = {}
    document = to_openapi(
        schema, components=components, openapi_version=version, strict=True
    )

    for value in (
        {"value": 1},
        {"value": 1, "kids": [{"value": 2, "kids": []}]},
        {"value": 1, "kids": [{"kids": []}]},
        {"value": 1, "kids": [{"value": "x"}]},
    ):
        assert _validates_in(document, components, version, value) is _accepts(
            schema, value
        )


@pytest.mark.parametrize("version", _VERSIONS)
@pytest.mark.parametrize("name", ["Tree", "A"])
def test_an_equal_entry_the_caller_has_is_reused(version: str, name: str) -> None:
    """Encoding into components that already hold the same definitions adds nothing."""
    components: dict[str, Any] = {}
    source = _TREE_COMPONENTS if name == "Tree" else _PAIR_COMPONENTS
    schema = _from_component(name, source)
    first = to_openapi(schema, components=components, openapi_version=version)
    before = json.loads(json.dumps(components))

    again = to_openapi(schema, components=components, openapi_version=version)

    assert again == first
    assert components == before


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_different_entry_by_the_same_name_is_never_replaced(version: str) -> None:
    """The caller's entry stays, and the definition takes a name of its own."""
    components: dict[str, Any] = {"schemas": {"Pet": {"type": "string"}}}

    document = to_openapi(
        probatio.from_json_schema(_PETS),
        components=components,
        openapi_version=version,
    )

    assert document["properties"]["pet"] == {"$ref": "#/components/schemas/Pet_2"}
    assert components["schemas"]["Pet"] == {"type": "string"}
    assert components["schemas"]["Pet_2"]["properties"] == {"name": {"type": "string"}}


@pytest.mark.parametrize("version", _VERSIONS)
def test_an_equal_entry_referring_to_a_replaced_one_is_not_reused(
    version: str,
) -> None:
    """``A`` equals the caller's ``A`` only while ``B`` is the caller's ``B`` too."""
    components: dict[str, Any] = {}
    schema = _from_component("A", _PAIR_COMPONENTS)
    to_openapi(schema, components=components, openapi_version=version)
    components["schemas"]["B"] = {"type": "string"}
    caller_a = json.loads(json.dumps(components["schemas"]["A"]))

    document = to_openapi(schema, components=components, openapi_version=version)

    assert document == {"$ref": "#/components/schemas/A_2"}
    assert components["schemas"]["A"] == caller_a
    assert components["schemas"]["B"] == {"type": "string"}
    assert components["schemas"]["A_2"]["properties"]["b"] == {
        "$ref": "#/components/schemas/B_2"
    }
    assert _validates_in(document, components, version, {"b": {"n": 1}})
    assert not _validates_in(document, components, version, {"b": "x"})


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_generated_name_the_caller_has_is_reused_when_equal(version: str) -> None:
    """A nested ``Self`` encoded twice into the same components is one definition."""
    components: dict[str, Any] = {}
    schema = Schema({"a": Schema({probatio.Optional("n"): [probatio.Self]})})

    first = to_openapi(schema, components=components, openapi_version=version)
    again = to_openapi(schema, components=components, openapi_version=version)

    assert first == again
    assert list(components["schemas"]) == ["schema1"]


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_decoded_ref_without_components_still_renders_open(version: str) -> None:
    """With nowhere to keep the target, the reference widens as it always did."""
    document = to_openapi(probatio.from_json_schema(_PETS), openapi_version=version)

    assert document["properties"] == {"pet": {}, "other": {}}


@pytest.mark.parametrize("version", _VERSIONS)
def test_strict_says_which_ref_needs_components(version: str) -> None:
    """The refusal names the reference and what would keep it."""
    with pytest.raises(
        probatio.SchemaError,
        match=r"the \$ref '#/\$defs/Pet' without components= to hold its target",
    ):
        to_openapi(
            probatio.from_json_schema(_PETS), openapi_version=version, strict=True
        )


_ROOT_SELF = Schema({"value": int, probatio.Optional("kids"): [probatio.Self]})


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_root_self_without_components_refers_to_the_document(version: str) -> None:
    """Without components the schema is the document, and ``#`` points at it."""
    document = to_openapi(_ROOT_SELF, openapi_version=version, strict=True)

    assert document["properties"]["kids"]["items"] == {"$ref": "#"}


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_root_self_with_components_hoists_the_root(version: str) -> None:
    """``#`` would be the OpenAPI document, so the root becomes a component too."""
    components: dict[str, Any] = {}
    document = to_openapi(
        _ROOT_SELF, components=components, openapi_version=version, strict=True
    )

    assert document == {"$ref": "#/components/schemas/schema1"}
    root = components["schemas"]["schema1"]
    assert root["properties"]["kids"]["items"] == document
    for value in ({"value": 1, "kids": [{"value": 2}]}, {"value": 1, "kids": [{}]}):
        assert _validates_in(document, components, version, value) is _accepts(
            _ROOT_SELF, value
        )


def test_a_schema_without_a_self_or_a_ref_adds_no_components() -> None:
    """Nothing to hoist leaves the caller's Components Object as it was."""
    components: dict[str, Any] = {}

    document = to_openapi(Schema({"a": int}), components=components)

    assert document == to_openapi(Schema({"a": int}))
    assert components == {}


@pytest.mark.parametrize("version", _VERSIONS)
@pytest.mark.parametrize(
    ("schema", "maybe"),
    [
        (Schema({"a": [Schema({probatio.Optional("n"): [probatio.Self]})]}), False),
        (
            Schema(
                {"a": Schema({"b": Schema({probatio.Optional("c"): [probatio.Self]})})}
            ),
            False,
        ),
        (
            Schema(
                {
                    probatio.Optional("k"): probatio.Msg(
                        {probatio.Optional("n"): [probatio.Self]}, "message"
                    )
                }
            ),
            False,
        ),
        (
            Schema(
                {
                    probatio.Optional("k"): probatio.Maybe(
                        {probatio.Optional("n"): [probatio.Self]}
                    )
                }
            ),
            True,
        ),
        (Schema(probatio.Maybe({probatio.Optional("n"): [probatio.Self]})), True),
    ],
    ids=["sequence", "two_levels", "nested_msg", "nested_maybe", "root_maybe"],
)
def test_a_nested_self_with_components_is_hoisted_exactly(
    version: str, schema: Schema, *, maybe: bool
) -> None:
    """Every route to a nested scope gets a component, and strict mode has no objection.

    OpenAPI 3.0 has no null type: the null beside a ``Maybe`` reference is a
    nullable object, which lets every object through, so there a ``Maybe``
    document is only checked for never turning away what the schema takes.
    """
    components: dict[str, Any] = {}
    document = to_openapi(
        schema, components=components, openapi_version=version, strict=True
    )

    assert components["schemas"]
    for value in (
        None,
        {},
        {"a": [{"n": [{"n": []}]}]},
        {"a": [{"n": [{"x": 1}]}]},
        {"a": {"b": {"c": [{"c": []}]}}},
        {"k": {"n": [{"n": [None]}]}},
        {"k": {"n": [None]}},
        {"n": [{"n": []}, None]},
    ):
        validates = _validates_in(document, components, version, value)
        if version == "3.0" and maybe:
            assert validates or not _accepts(schema, value), value
        else:
            assert validates is _accepts(schema, value), value


def test_an_exact_sequence_position_with_components_is_a_scope_of_its_own() -> None:
    """A ``Self`` in one position refers to that position, never the whole array."""
    schema = Schema(
        probatio.ExactSequence([{probatio.Optional("n"): [probatio.Self]}, int])
    )
    components: dict[str, Any] = {}
    document = to_openapi(schema, components=components, openapi_version="3.1.0")

    assert document["prefixItems"][0] == {"$ref": "#/components/schemas/schema1"}
    assert document["prefixItems"][1] == {"type": "integer"}
    for value in ([{"n": [{"n": []}]}, 1], [{"n": [[{}, 1]]}, 1]):
        assert _validates_in(document, components, "3.1.0", value) is _accepts(
            schema, value
        )


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_nullable_reference_accepts_null(version: str) -> None:
    """3.0 ignores ``nullable`` beside a ``$ref``, so null gets a branch of its own."""
    schema = probatio.from_openapi(
        {"anyOf": [{"$ref": "#/components/schemas/Pet"}], "nullable": True},
        components={"schemas": {"Pet": {"type": "string"}}},
    )
    components: dict[str, Any] = {}
    document = to_openapi(schema, components=components, openapi_version=version)

    assert "nullable" not in document
    assert _validates_in(document, components, version, None)
    assert _validates_in(document, components, version, "x")
    assert not _validates_in(document, components, version, 1)


def test_a_nullable_root_self_accepts_null_on_3_0() -> None:
    """The same holds for the reference to the root: 3.0 would ignore the flag."""
    schema = Schema({probatio.Optional("a"): probatio.Any(None, probatio.Self)})
    document = to_openapi(schema)

    assert _validates(document, "3.0", {"a": None})
    assert _validates(document, "3.0", {"a": {"a": None}})


def test_a_keyword_beside_a_reference_holds_on_3_0() -> None:
    """3.0 ignores what sits next to a ``$ref``, so it moves into an ``allOf``."""
    schema = probatio.from_json_schema(
        {"$ref": "#/$defs/n", "minimum": 0, "$defs": {"n": {"type": "integer"}}}
    )
    components: dict[str, Any] = {}
    document = to_openapi(schema, components=components)

    assert document == {
        "allOf": [{"$ref": "#/components/schemas/n"}, {"minimum": 0}],
    }
    assert _validates_in(document, components, "3.0", 1)
    assert not _validates_in(document, components, "3.0", -1)
    assert not _validates_in(document, components, "3.0", "x")


def test_a_one_of_over_a_reference_null_widens_relaxes_to_any_of() -> None:
    """A 3.0 null spelled as an object matches objects, through a chain of references.

    ``Inner`` admits null with a nullable-object branch, which also takes every
    object. ``Outer`` is only a reference to it, so an object matches both
    branches of the ``oneOf``, which would then turn away what exactly one
    branch of the schema accepts.
    """
    schema = probatio.from_openapi(
        {
            "oneOf": [
                {"$ref": "#/components/schemas/Outer"},
                {"type": "object", "properties": {}, "additionalProperties": True},
            ]
        },
        components={
            "schemas": {
                "Outer": {"$ref": "#/components/schemas/Inner"},
                "Inner": {
                    "anyOf": [{"type": "integer"}, {"type": "string"}],
                    "nullable": True,
                },
            }
        },
    )
    components: dict[str, Any] = {}
    document = to_openapi(schema, components=components)

    assert "oneOf" not in json.dumps(document)
    assert _accepts(schema, {"x": 1})
    assert _validates_in(document, components, "3.0", {"x": 1})


def test_a_failed_encode_writes_nothing_into_components() -> None:
    """A strict refusal after a definition was hoisted leaves the caller's dict alone."""
    schema = probatio.from_json_schema(
        {
            "type": "object",
            "properties": {
                "pet": {"$ref": "#/$defs/Pet"},
                "mail": {"not": {"type": "string", "format": "email"}},
            },
            "$defs": {"Pet": {"type": "string"}},
        }
    )
    components: dict[str, Any] = {"schemas": {"Other": {"type": "integer"}}}

    with pytest.raises(probatio.SchemaError):
        to_openapi(schema, components=components, strict=True)

    assert components == {"schemas": {"Other": {"type": "integer"}}}


@pytest.mark.parametrize(
    ("components", "message"),
    [
        ([], "must be an OpenAPI Components Object"),
        ({"schemas": []}, r"components\['schemas'\] must map names"),
    ],
    ids=["not_a_dict", "schemas_not_a_dict"],
)
def test_components_that_are_no_components_object_are_refused(
    components: Any, message: str
) -> None:
    """A malformed Components Object is an error before anything is rendered."""
    with pytest.raises(probatio.SchemaError, match=message):
        to_openapi(probatio.from_json_schema(_PETS), components=components)


def test_an_entry_added_while_rendering_is_not_replaced() -> None:
    """A serializer filling the components by the same name mid-call is refused."""
    components: dict[str, Any] = {}

    def serializer(node: object) -> object:
        """Claim the marker by writing a clashing entry into the components."""
        if node is _components_marker:
            components["schemas"] = {"Pet": {"type": "integer"}}
            return {}
        return UNSUPPORTED

    schema = Schema(probatio.All(_components_marker, probatio.from_json_schema(_PETS)))

    with pytest.raises(probatio.SchemaError, match="added while the schema"):
        to_openapi(schema, components=components, custom_serializer=serializer)

    assert components == {"schemas": {"Pet": {"type": "integer"}}}


def _components_marker(value: object) -> object:
    """Stand for a part of a schema a custom serializer renders."""
    return value


@pytest.mark.parametrize("version", _VERSIONS)
def test_an_orphaned_component_is_left_out(version: str) -> None:
    """A reference under a ``not`` that widens leaves no component behind."""
    schema = probatio.from_json_schema(
        {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/$defs/Pet"},
                "b": {"not": {"$ref": "#/$defs/Mail"}},
            },
            "$defs": {
                "Pet": {"type": "string"},
                "Mail": {"type": "string", "format": "email"},
            },
        }
    )
    components: dict[str, Any] = {"schemas": {"Unused": {"type": "integer"}}}

    to_openapi(schema, components=components, openapi_version=version)

    assert list(components["schemas"]) == ["Unused", "Pet"]


def test_a_definition_already_widened_stays_widened_through_its_references() -> None:
    """A definition widened by null on its own, and through what it refers to, is one."""
    schema = probatio.from_openapi(
        {"$ref": "#/components/schemas/Outer"},
        components={
            "schemas": {
                "Outer": {
                    "anyOf": [
                        {"$ref": "#/components/schemas/Inner"},
                        {"type": "boolean"},
                    ],
                    "nullable": True,
                },
                "Inner": {
                    "anyOf": [{"type": "integer"}, {"type": "string"}],
                    "nullable": True,
                },
            }
        },
    )
    components: dict[str, Any] = {}
    document = to_openapi(schema, components=components)

    for value in (None, 1, "x", True):
        assert _validates_in(document, components, "3.0", value)


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_reference_the_components_cannot_answer_is_left_as_written(
    version: str,
) -> None:
    """A serializer's reference to a name nobody defines keeps nothing else alive."""

    def serializer(node: object) -> object:
        """Claim the marker with a reference into the components."""
        if node is _components_marker:
            return {"$ref": "#/components/schemas/Elsewhere"}
        return UNSUPPORTED

    components: dict[str, Any] = {}
    document = to_openapi(
        Schema({"a": _components_marker}),
        components=components,
        custom_serializer=serializer,
        openapi_version=version,
    )

    assert document["properties"]["a"] == {"$ref": "#/components/schemas/Elsewhere"}
    assert components == {}


_WIDENING_NOT = {
    "type": "object",
    "properties": {
        "a": {"$ref": "#/$defs/Pet"},
        "b": {"not": {"$ref": "#/$defs/Mail"}},
    },
    "$defs": {
        "Pet": {"type": "string"},
        "Mail": {"type": "string", "format": "email"},
    },
}


def _claims_with(rendering: object) -> Any:
    """Build a custom serializer that renders the marker as ``rendering``."""

    def serializer(node: object) -> object:
        """Render the marker, defer for the rest."""
        if node is _components_marker:
            return rendering
        return UNSUPPORTED

    return serializer


@pytest.mark.parametrize(
    "ref", ["#/components/schemas/Mail", "#/components/%73chemas/Mai%6c"]
)
def test_a_component_a_custom_serializer_refers_to_is_kept(ref: str) -> None:
    """A reference keeps its component alive, however the pointer is spelled."""
    schema = Schema(
        {"m": _components_marker, "p": probatio.from_json_schema(_WIDENING_NOT)}
    )
    components: dict[str, Any] = {}

    to_openapi(
        schema, components=components, custom_serializer=_claims_with({"$ref": ref})
    )

    assert set(components["schemas"]) == {"Pet", "Mail"}


@pytest.mark.parametrize("keyword", ["enum", "const", "default", "example", "x-ref"])
def test_a_reference_inside_literal_data_keeps_no_component(keyword: str) -> None:
    """A ``$ref`` written as a value is data, so the orphan it names still goes."""
    literal = {"$ref": "#/components/schemas/Mail"}
    rendering = {keyword: [literal] if keyword == "enum" else literal}
    schema = Schema(
        {"m": _components_marker, "p": probatio.from_json_schema(_WIDENING_NOT)}
    )
    components: dict[str, Any] = {}

    document = to_openapi(
        schema, components=components, custom_serializer=_claims_with(rendering)
    )

    assert set(components["schemas"]) == {"Pet"}
    assert document["properties"]["m"] == rendering


def test_a_reference_inside_literal_data_is_not_renamed_on_reuse() -> None:
    """Pointing a definition at the entry it equals leaves an ``enum`` value alone."""
    components: dict[str, Any] = {}
    to_openapi(probatio.from_json_schema(_PETS), components=components)
    literal = {"enum": [{"$ref": "#/components/schemas/Pet_2"}]}
    schema = Schema({"m": _components_marker, "p": probatio.from_json_schema(_PETS)})

    document = to_openapi(
        schema, components=components, custom_serializer=_claims_with(literal)
    )

    assert document["properties"]["m"] == literal
    assert document["properties"]["p"]["properties"]["pet"] == {
        "$ref": "#/components/schemas/Pet"
    }
    assert set(components["schemas"]) == {"Pet"}


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("#/components/%73chemas/Pet_2", "#/components/schemas/Pet"),
        (
            "#/components/schemas/Pet_2/properties/name",
            "#/components/schemas/Pet/properties/name",
        ),
    ],
    ids=["percent-encoded", "into-the-definition"],
)
def test_a_reference_spelled_otherwise_follows_a_reused_entry(
    written: str, expected: str
) -> None:
    """A serializer's reference into a definition that steps aside is retargeted too."""
    components: dict[str, Any] = {}
    to_openapi(probatio.from_json_schema(_PETS), components=components)
    schema = Schema({"m": _components_marker, "p": probatio.from_json_schema(_PETS)})

    document = to_openapi(
        schema,
        components=components,
        custom_serializer=_claims_with({"$ref": written}),
    )

    assert document["properties"]["m"] == {"$ref": expected}
    assert set(components["schemas"]) == {"Pet"}


def test_a_nullable_enum_component_merges_on_3_1() -> None:
    """On 3.1 a reference to a nullable enum merges with a sibling bound."""
    schema = probatio.from_openapi(
        {"allOf": [{"$ref": "#/components/schemas/N"}, {"minLength": 1}]},
        components={"schemas": {"N": {"enum": ["a", None]}}},
    )
    components: dict[str, Any] = {}

    document = to_openapi(schema, components=components, openapi_version="3.1.0")

    assert document == {"$ref": "#/components/schemas/N", "minLength": 1}
    assert components["schemas"]["N"] == {
        "type": ["string", "null"],
        "enum": ["a", None],
    }


def test_an_entry_the_caller_has_keeps_what_it_refers_to() -> None:
    """Pruning follows references through the caller's entries, and drops none of them."""
    components: dict[str, Any] = {
        "schemas": {
            # One reference here goes nowhere: the caller's to keep, not ours.
            "Mine": {
                "allOf": [
                    {"$ref": "#/components/schemas/Mail"},
                    {"$ref": "#/components/schemas/Nowhere"},
                ]
            },
        }
    }
    schema = Schema(
        {"m": _components_marker, "p": probatio.from_json_schema(_WIDENING_NOT)}
    )

    document = to_openapi(
        schema,
        components=components,
        custom_serializer=_claims_with({"$ref": "#/components/schemas/Mine"}),
    )

    # ``Mail`` is only reached through the caller's ``Mine``: the ``not`` that
    # referred to it widened away.
    assert document["properties"]["m"] == {"$ref": "#/components/schemas/Mine"}
    assert set(components["schemas"]) == {"Mine", "Mail", "Pet"}


def test_a_deep_pointer_pairs_with_the_entry_its_definition_reuses() -> None:
    """A pointer into a definition only matches one into the entry that definition is."""
    ours = {"$ref": "#/components/schemas/B_2/properties/name"}
    names = {"B_2"}

    assert same_up_to_references(
        ours,
        {"$ref": "#/components/schemas/B/properties/name"},
        COMPONENTS_POINTER,
        {("B_2", "B")},
        names,
    )
    # Spelled the same, but ``B_2`` is not what the other side pairs it with.
    assert not same_up_to_references(
        ours, dict(ours), COMPONENTS_POINTER, {("B_2", "B")}, names
    )
    assert not same_up_to_references(
        ours,
        {"$ref": "#/components/schemas/B/properties/other"},
        COMPONENTS_POINTER,
        {("B_2", "B")},
        names,
    )


def test_a_kept_name_that_looks_generated_is_reused_on_the_next_call() -> None:
    """A decoded ``schema1`` that stepped aside is found again, not written anew."""
    schema = probatio.from_json_schema(
        {
            "type": "object",
            "properties": {"a": {"$ref": "#/$defs/schema1"}},
            "$defs": {"schema1": {"type": "string"}},
        }
    )
    components: dict[str, Any] = {"schemas": {"schema1": {"type": "integer"}}}

    first = to_openapi(schema, components=components)
    second = to_openapi(schema, components=components)

    assert first == second
    assert len(components["schemas"]) == 2


def test_read_only_stays_on_the_property_beside_a_reference_on_3_0() -> None:
    """``readOnly`` decides what a request needs, so it stays where 3.0 reads it."""
    components: dict[str, Any] = {"schemas": {"Mine": {"type": "string"}}}
    schema = Schema({"m": _components_marker})

    document = to_openapi(
        schema,
        components=components,
        openapi_version="3.0",
        custom_serializer=_claims_with(
            {"$ref": "#/components/schemas/Mine", "readOnly": True}
        ),
    )

    assert document["properties"]["m"] == {
        "allOf": [{"$ref": "#/components/schemas/Mine"}],
        "readOnly": True,
    }


_NULLABLE_COMPONENTS = {
    "schemas": {
        "N": {
            "anyOf": [{"type": "integer"}, {"type": "string"}],
            "nullable": True,
        }
    }
}


def test_a_not_over_a_component_null_widens_opens() -> None:
    """On 3.0 a nullable ``anyOf`` takes every object, so a ``not`` over it cannot stay."""
    schema = probatio.from_openapi(
        {"not": {"$ref": "#/components/schemas/N"}}, components=_NULLABLE_COMPONENTS
    )
    components: dict[str, Any] = {}

    document = to_openapi(schema, components=components, openapi_version="3.0")

    assert _accepts(schema, {})
    assert _validates_in(document, components, "3.0", {})
    with pytest.raises(probatio.SchemaError, match="not whose subschema"):
        to_openapi(schema, components={}, openapi_version="3.0", strict=True)


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_name_a_component_cannot_have_gets_a_generated_one(version: str) -> None:
    """A Components Object takes letters, digits, ``.``, ``_`` and ``-`` only."""
    decoded = {
        "$ref": "#/$defs/a~1b",
        "$defs": {
            "a/b": {"type": "object", "properties": {"n": {"$ref": "#/$defs/a~1b"}}}
        },
    }
    schema = probatio.from_json_schema(decoded)
    components: dict[str, Any] = {}

    document = to_openapi(schema, components=components, openapi_version=version)

    assert document == {"$ref": "#/components/schemas/schema1"}
    assert list(components["schemas"]) == ["schema1"]
    assert set(probatio.to_json_schema(schema)["$defs"]) == {"a/b"}


@pytest.mark.parametrize(
    ("schema", "start"),
    [
        (probatio.from_json_schema(_PETS), {}),
        (probatio.from_json_schema(_PETS), {"schemas": {"Pet": {"type": "string"}}}),
        (_from_component("Tree", _TREE_COMPONENTS), {}),
        (_from_component("A", _PAIR_COMPONENTS), {}),
        (
            _from_component("A", _PAIR_COMPONENTS),
            {"schemas": {"A": {"type": "string"}}},
        ),
    ],
    ids=["pets", "pets_collision", "tree", "pair", "pair_collision"],
)
def test_encoding_again_into_the_same_components_changes_nothing(
    schema: Schema, start: dict[str, Any]
) -> None:
    """The second, third and fourth call reuse what the first one wrote."""
    components = json.loads(json.dumps(start))
    first = to_openapi(schema, components=components)
    written = json.loads(json.dumps(components))

    for _ in range(3):
        assert to_openapi(schema, components=components) == first
        assert components == written


def test_a_nested_encoding_does_not_count_against_the_outer_one() -> None:
    """What a serializer's own ``to_openapi`` call widens is not the outer call's."""

    def serializer(node: object) -> object:
        """Encode a schema that widens on 3.0, then defer."""
        if node is str:
            to_openapi(Schema(probatio.Maybe(probatio.Any(int, str))))
        return UNSUPPORTED

    schema = Schema(probatio.SomeOf([int, str], min_valid=1, max_valid=1))

    document = to_openapi(schema, custom_serializer=serializer, strict=True)

    assert document == {"oneOf": [{"type": "integer"}, {"type": "string"}]}


def test_components_replaced_by_a_serializer_are_the_ones_written_against() -> None:
    """Reuse and pruning look at the entries there are once the schema is rendered."""
    components: dict[str, Any] = {}
    to_openapi(probatio.from_json_schema(_PETS), components=components)

    def serializer(node: object) -> object:
        """Throw the entries away, then render the marker as anything."""
        if node is _components_marker:
            components["schemas"] = {}
            return {}
        return UNSUPPORTED

    schema = Schema({"m": _components_marker, "p": probatio.from_json_schema(_PETS)})
    document = to_openapi(schema, components=components, custom_serializer=serializer)

    for value in ({"m": 1, "p": {"pet": {"name": "x"}}}, {"m": 1, "p": {"pet": 1}}):
        assert _validates_in(document, components, "3.0", value) is _accepts(
            schema, value
        )


def test_an_annotation_beside_a_reference_is_kept_on_3_0() -> None:
    """OpenAPI 3.0 ignores what stands beside a ``$ref``, so the reference is wrapped."""
    schema = probatio.from_json_schema(
        {
            "type": "object",
            "properties": {
                "t": {"$ref": "#/$defs/T", "writeOnly": True, "description": "d"}
            },
            "$defs": {"T": {"type": "string"}},
        }
    )

    document = to_openapi(schema, components={}, openapi_version="3.0")

    assert document["properties"]["t"] == {
        "allOf": [{"$ref": "#/components/schemas/T"}],
        "description": "d",
        "writeOnly": True,
    }


@pytest.mark.parametrize("null", [None, type(None)])
def test_a_maybe_over_null_never_asks_the_serializer_for_null(null: object) -> None:
    """Null renders as null itself on 3.0, whatever a serializer would make of ``None``."""

    def serializer(node: object) -> object:
        """Claim ``None`` as a string."""
        if node is None:
            return {"type": "string"}
        return UNSUPPORTED

    document = to_openapi(
        Schema(probatio.Maybe(null)),
        custom_serializer=serializer,
        openapi_version="3.0",
    )

    assert _validates(document, "3.0", None)
    assert not _validates(document, "3.0", "x")


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_nested_scope_encoded_again_is_the_one_written_before(version: str) -> None:
    """An ``enum``, a reference elsewhere, and a reference in a branch all reuse it."""
    scope = Schema(
        {
            probatio.Optional("n"): [probatio.Self],
            probatio.Optional("c"): probatio.In(["a", "b"]),
            probatio.Optional("m"): _components_marker,
        }
    )
    schema = Schema({"a": probatio.Any(None, scope)})
    serializer = _claims_with({"$ref": "https://example.com/m"})
    components: dict[str, Any] = {}
    first = to_openapi(
        schema,
        components=components,
        custom_serializer=serializer,
        openapi_version=version,
    )

    again = to_openapi(
        schema,
        components=components,
        custom_serializer=serializer,
        openapi_version=version,
    )

    assert again == first
    assert list(components["schemas"]) == ["schema1"]


def _drop_id_reject_rest(key: object) -> int:
    """A per-key extra policy: drop ``id``, reject every other unknown key."""
    return probatio.REMOVE_EXTRA if key == "id" else probatio.PREVENT_EXTRA


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_callable_extra_renders_open_and_strict_refuses_it(version: str) -> None:
    """A callable policy renders open like ALLOW_EXTRA, a widening strict refuses."""
    schema = Schema({"a": int, "n": {"b": int}}, extra=_drop_id_reject_rest)
    document = to_openapi(schema, openapi_version=version)

    assert document["additionalProperties"] is True
    assert document["properties"]["n"]["additionalProperties"] is True
    for value in ({"a": 1, "id": 2}, {"a": 1, "x": 2}, {"n": {"b": 1, "id": 2}}):
        if _accepts(schema, value):
            assert _validates(document, version, value)
    with pytest.raises(probatio.SchemaError, match="per-key extra= callable"):
        to_openapi(schema, openapi_version=version, strict=True)


def test_a_callable_extra_no_name_reaches_is_exact() -> None:
    """With a key that takes every name the callable is never asked, so strict allows it."""
    document = to_openapi(Schema({str: int}, extra=_drop_id_reject_rest), strict=True)

    assert document == to_openapi(Schema({str: int}))


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_part_after_a_callable_that_drops_keys_is_never_narrower(
    version: str,
) -> None:
    """A callable may drop keys, so the parts after it are not read as seeing the input."""
    schema = Schema(
        probatio.All({"x": int}, {"y": int}), extra=lambda _key: probatio.REMOVE_EXTRA
    )
    document = to_openapi(schema, openapi_version=version)

    assert _accepts(schema, {"x": 1, "y": "bad"})
    assert _validates(document, version, {"x": 1, "y": "bad"})


def _strict_refusal(encode: Callable[[], object]) -> str | None:
    """Return the error a strict encoding raises, or None when it succeeds."""
    try:
        encode()
    except probatio.SchemaError as exc:
        return str(exc)
    return None


@pytest.mark.parametrize(
    "keys",
    [
        {
            probatio.Remove(probatio.Match("^x")): object,
            probatio.Forbidden(str): object,
        },
        {probatio.Remove(probatio.Match("^x")): int, str: object},
        {probatio.Forbidden(str): object},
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
    allowing = Schema({"a": int, **keys}, extra=probatio.ALLOW_EXTRA)
    document = to_openapi(schema, openapi_version="3.1.0")

    assert document == to_openapi(allowing, openapi_version="3.1.0")
    for value in (
        {"a": 1},
        {"a": 1, "id": 2},
        {"a": 1, "xb": 2},
        {"a": 1, "xb": "s"},
        {"b": 1},
    ):
        if _accepts(schema, value):
            assert _validates(document, "3.1.0", value), value
    assert _strict_refusal(
        lambda: to_openapi(schema, openapi_version="3.1.0", strict=True)
    ) == _strict_refusal(
        lambda: to_openapi(allowing, openapi_version="3.1.0", strict=True)
    )


def test_a_callable_extra_behind_a_catch_all_remove_is_a_widening() -> None:
    """A ``Remove`` that takes every name passes on what it refuses, and the callable sees it."""
    schema = Schema({"a": int, probatio.Remove(str): int}, extra=_drop_id_reject_rest)

    with pytest.raises(probatio.SchemaError, match="per-key extra= callable"):
        to_openapi(schema, openapi_version="3.1.0", strict=True)


_OPEN_OBJECT = {"type": "object", "additionalProperties": True}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (All(dict), _OPEN_OBJECT),
        (All(dict, probatio.Length(min=1)), {**_OPEN_OBJECT, "minProperties": 1}),
        (All(probatio.Length(min=1), dict), {**_OPEN_OBJECT, "minProperties": 1}),
        (All(dict, int), {"allOf": [_OPEN_OBJECT, {"type": "integer"}]}),
        (
            All(dict, probatio.Range(min=1)),
            {"allOf": [_OPEN_OBJECT, {"type": "number", "minimum": 1}]},
        ),
        (
            All(dict, {"a": int}),
            {
                "type": "object",
                "properties": {"a": {"type": "integer"}},
                "additionalProperties": False,
            },
        ),
    ],
    ids=[
        "alone",
        "before a length",
        "after a length",
        "beside an integer",
        "beside a range",
        "beside a mapping",
    ],
)
def test_a_dict_part_types_the_all(
    node: object, expected: object, version: str
) -> None:
    """A ``dict`` part is the object it says, and only a mapping beside it absorbs it."""
    assert to_openapi(Schema(node), openapi_version=version, strict=True) == expected


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_dict_part_beside_an_integer_takes_nothing(version: str) -> None:
    """``All(dict, int)`` accepts no value, and neither does its document."""
    schema = Schema(All(dict, int))
    document = to_openapi(schema, openapi_version=version)

    for value in ({}, {"a": 1}, 1, "s", [1], None):
        assert not _accepts(schema, value)
        assert not _validates(document, version, value)


def _described_coerce(value: object) -> int:
    """Convert a value to an integer, described to the encoders as ``Coerce(int)``."""
    return int(value)  # type: ignore[call-overload]


_described_coerce.__probatio_encode_as__ = probatio.Coerce(int)  # type: ignore[attr-defined]


# An ``All`` with a converter after another part, what it renders as, and values
# to try. The converter and every part after it are left out.
_CONVERTER_AFTER_A_PART = {
    "Coerce(int) after str": (
        All(str, probatio.Coerce(int)),
        {"type": "string"},
        ["8080", "x", 8080, None],
    ),
    "Coerce(dict) after list": (
        All(list, probatio.Coerce(dict)),
        {"type": "array", "items": {}},
        [[("a", 1)], [1], {"a": 1}, "ab"],
    ),
    "in a Msg": (
        All(str, probatio.Msg(probatio.Coerce(int), "not a number")),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "first in a nested All": (
        All(str, All(probatio.Coerce(int), probatio.Range(min=1))),
        {"type": "string"},
        ["8080", "0", "x", 8080],
    ),
    "described": (
        All(str, _described_coerce),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "with parts after it": (
        All(str, probatio.Length(min=2), probatio.Coerce(int), probatio.Range(min=1)),
        {"type": "string", "minLength": 2},
        ["8080", "0", "1", 8080],
    ),
    "in a Schema": (
        All(str, probatio.Schema(probatio.Coerce(int))),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "inside a first part in a Schema": (
        All(probatio.Schema(All(str, probatio.Coerce(int))), int),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "inside a first part": (
        All(All(str, probatio.Coerce(int)), int),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "inside a first part in a Msg": (
        All(probatio.Msg(All(str, probatio.Coerce(int)), "bad"), int),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "in an Any branch of a first part": (
        All(probatio.Any(probatio.Coerce(int), str), int),
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        ["8", "x", 8],
    ),
    "in an Any branch of a later part": (
        All(str, probatio.Any(probatio.Coerce(int), str), int),
        {"type": "string"},
        ["8", "x", 8],
    ),
    "in an Any branch beside a float": (
        All(str, probatio.Any(probatio.Coerce(int), float)),
        {"type": "string"},
        ["8", "x", 8.5],
    ),
    "in a Maybe of a later part": (
        All(str, Maybe(probatio.Coerce(int))),
        {"type": "string"},
        ["8", "x", None],
    ),
    "in a Union branch": (
        All(probatio.Union(probatio.Coerce(int), str), int),
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        ["8", "x", 8],
    ),
    "in a SomeOf branch": (
        All(probatio.SomeOf([probatio.Coerce(int), str], min_valid=1), int),
        {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        ["8", "x", 8],
    ),
    "inside a later part": (
        All(
            str,
            All(str, probatio.Length(min=2), probatio.Coerce(int)),
            probatio.Range(min=1),
        ),
        {"type": "string", "minLength": 2},
        ["8080", "0", "1", 8080],
    ),
    "first in a nested All after a type": (
        All(str, All(object, probatio.Coerce(int))),
        {"type": "string"},
        ["8", "x", 8],
    ),
    "first in a nested All after a bound": (
        All(str, All(probatio.Length(), probatio.Coerce(int))),
        {"type": "string"},
        ["8080", "x", 8080],
    ),
    "first in a nested All after an empty All": (
        All(str, All(All(), probatio.Coerce(int))),
        {"type": "string"},
        ["8", "x", 8],
    ),
    "first in a nested All in an Any branch": (
        All(str, probatio.Any(All(probatio.Length(), probatio.Coerce(int)), float)),
        {"type": "string", "anyOf": [{}, {"type": "number"}]},
        ["8", "x", 8, 8.5],
    ),
}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("node", "expected", "values"),
    _CONVERTER_AFTER_A_PART.values(),
    ids=list(_CONVERTER_AFTER_A_PART),
)
def test_a_converter_after_another_part_ends_the_all(
    node: object, expected: object, values: list[object], version: str
) -> None:
    """The parts before the converter render, every accepted value passes, strict refuses."""
    schema = Schema(node)
    document = to_openapi(schema, openapi_version=version)

    assert canonical_openapi(document) == canonical_openapi(expected)
    for value in values:
        if _accepts(schema, value):
            assert _validates(document, version, value), value
    with pytest.raises(probatio.SchemaError, match="a converter after another part"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_converter_after_a_leading_ensure_list_ends_the_all(version: str) -> None:
    """The leading ``EnsureList`` is a part before the converter, so the converter is cut."""
    schema = Schema(All(probatio.EnsureList(str), probatio.Coerce(tuple)))

    assert to_openapi(schema, openapi_version=version) == to_openapi(
        Schema(probatio.EnsureList(str)), openapi_version=version
    )
    with pytest.raises(probatio.SchemaError, match="a converter after another part"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            All(probatio.Coerce(int), probatio.Range(min=1)),
            {"type": "integer", "minimum": 1},
        ),
        (All(probatio.Coerce(dict), dict), _OPEN_OBJECT),
        (
            All(probatio.Msg(probatio.Coerce(int), "bad"), probatio.Range(min=1)),
            {"type": "integer", "minimum": 1},
        ),
        (All(probatio.Coerce(int)), {"type": "integer"}),
        (
            All(
                All(probatio.Coerce(int), probatio.Range(min=1)), probatio.Range(max=9)
            ),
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
def test_a_converter_first_renders_its_target(
    node: object, expected: object, version: str
) -> None:
    """A converter that sees the input renders its target and the parts after it."""
    assert to_openapi(Schema(node), openapi_version=version, strict=True) == expected


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    "node",
    [
        All(probatio.Any(None, str), probatio.Length(min=1)),
        All(Maybe(str), probatio.Length(max=3)),
        All(Maybe(probatio.Coerce(int)), Maybe(probatio.Range(min=1))),
    ],
    ids=["Any with None", "Maybe", "Maybe(Coerce(int)) first"],
)
def test_branches_without_a_late_converter_cut_nothing(
    node: object, version: str
) -> None:
    """Branches with no converter, or a ``Maybe`` converting first, render in full."""
    document = to_openapi(Schema(node), openapi_version=version, strict=True)

    assert len(document["allOf"]) == 2


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_plain_callable_after_a_part_is_no_converter(version: str) -> None:
    """A callable the encoders know nothing about hands its value on, so nothing is cut."""

    def string(value: str) -> str:
        """Pass a string on, the way Home Assistant's ``cv.string`` does."""
        return str(value)

    document = to_openapi(
        Schema(All(str, string)), openapi_version=version, strict=True
    )

    assert document == {"type": "string"}


def _digits_serializer() -> tuple[Callable[[object], object], list[object]]:
    """Return a serializer that renders a ``Coerce`` as digit strings, and its log.

    The log holds every node the serializer was offered, so a test can check
    that none was offered twice.
    """
    offered: list[object] = []

    def serializer(node: object) -> object:
        """Render a Coerce as the digit strings it takes; defer on anything else."""
        offered.append(node)
        if isinstance(node, probatio.Coerce):
            return {"type": "string", "pattern": "^[0-9]+$"}
        return UNSUPPORTED

    return serializer, offered


def _offered_once(offered: list[object]) -> bool:
    """Whether no node was offered to the serializer twice."""
    return len({id(node) for node in offered}) == len(offered)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    "node",
    [
        All(str, probatio.Coerce(int)),
        All(str, probatio.Msg(probatio.Coerce(int), "bad")),
        All(str, All(probatio.Coerce(int))),
        All(str, _described_coerce),
    ],
    ids=["bare", "in a Msg", "in a nested All", "described"],
)
def test_a_custom_answer_on_the_way_to_a_converter_stays(
    node: object, version: str, *, strict: bool
) -> None:
    """A claim anywhere on the way to the converter stands, asked once, and nothing is cut."""
    serializer, offered = _digits_serializer()

    document = to_openapi(
        Schema(node),
        openapi_version=version,
        custom_serializer=serializer,
        strict=strict,
    )

    assert document == {"type": "string", "pattern": "^[0-9]+$"}
    assert _offered_once(offered)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_for_a_schema_wrapping_a_converter_stays(
    version: str, *, strict: bool
) -> None:
    """A claimed ``Schema`` around the converter keeps its answer, asked once."""
    wrapper = probatio.Schema(probatio.Coerce(int))
    offered: list[object] = []

    def serializer(node: object) -> object:
        """Render the wrapper as the digit strings it takes; defer on anything else."""
        offered.append(node)
        if node is wrapper:
            return {"type": "string", "pattern": "^[0-9]+$"}
        return probatio.UNSUPPORTED

    document = to_openapi(
        Schema(All(str, wrapper)),
        openapi_version=version,
        custom_serializer=serializer,
        strict=strict,
    )

    assert document == {"type": "string", "pattern": "^[0-9]+$"}
    assert _offered_once(offered)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_for_a_converter_branch_stays(
    version: str, *, strict: bool
) -> None:
    """A claimed converter branch of a SomeOf keeps its answer, asked once."""
    serializer, offered = _digits_serializer()
    schema = Schema(probatio.SomeOf([str, probatio.Coerce(int)], min_valid=2))

    document = to_openapi(
        schema, openapi_version=version, custom_serializer=serializer, strict=strict
    )

    assert document == {
        "allOf": [{"type": "string"}, {"type": "string", "pattern": "^[0-9]+$"}]
    }
    assert _offered_once(offered)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_branch_converting_inside_ends_a_someof_after_it(version: str) -> None:
    """A branch that converts inside renders, and the branches after it are left out."""
    schema = Schema(probatio.SomeOf([All(str, probatio.Coerce(int)), int], min_valid=2))
    document = to_openapi(schema, openapi_version=version)

    assert document == {"allOf": [{"type": "string"}]}
    assert _accepts(schema, "8080")
    assert _validates(document, version, "8080")
    with pytest.raises(probatio.SchemaError, match="a converter after another"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_converter_branch_after_another_ends_a_someof(version: str) -> None:
    """When every branch passes in turn, a converter after another one ends the allOf."""
    schema = Schema(probatio.SomeOf([str, probatio.Coerce(int)], min_valid=2))
    document = to_openapi(schema, openapi_version=version)

    assert document == {"allOf": [{"type": "string"}]}
    assert _accepts(schema, "8080")
    assert _validates(document, version, "8080")
    with pytest.raises(probatio.SchemaError, match="a converter after another branch"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_converter_branch_first_in_a_someof_renders_its_target(version: str) -> None:
    """A converter as the first branch sees the input, so every branch renders."""
    schema = Schema(probatio.SomeOf([probatio.Coerce(int), int], min_valid=2))

    assert to_openapi(schema, openapi_version=version, strict=True) == {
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
        All([str], [probatio.Coerce(int)]),
        {"type": "array", "items": {"type": "string"}},
        [["8"], ["x"], [8], []],
    ),
    "mapping value after a mapping": (
        All({"a": str}, {"a": probatio.Coerce(int)}),
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "additionalProperties": False,
        },
        [{"a": "8"}, {"a": "x"}, {"a": 8}, {}],
    ),
    "list item with a length after it": (
        All(list, [probatio.Coerce(int)], probatio.Length(min=1)),
        {"type": "array", "items": {}},
        [["8"], [], [8], "8"],
    ),
    "list item after a list of several": (
        All([str, int], [probatio.Coerce(int)]),
        {
            "type": "array",
            "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        },
        [["8", 8], ["x"], []],
    ),
    "list of several with a converter first": (
        All([probatio.Coerce(int), str], [int]),
        {
            "type": "array",
            "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        },
        [["8"], ["x"], [8]],
    ),
    "nested list item": (
        All([[str]], [[probatio.Coerce(int)]]),
        {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
        [[["8"]], [["x"]], [[8]]],
    ),
    "list item converting inside": (
        All([All(str, probatio.Coerce(int))], [int]),
        {"type": "array", "items": {"type": "string"}},
        [["8"], ["x"], [8]],
    ),
    "value of a type key": (
        All({str: str}, {str: probatio.Coerce(int)}),
        {"type": "object", "additionalProperties": {"type": "string"}},
        [{"a": "8"}, {"a": "x"}, {"a": 8}],
    ),
    "list item converting after a part that renders nothing": (
        All([str], [All(All(), probatio.Coerce(int))]),
        {"type": "array", "items": {"type": "string"}},
        [["8"], ["x"], [8]],
    ),
}


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("node", "expected", "values"),
    _CONTAINER_CONVERTER_CUTS.values(),
    ids=list(_CONTAINER_CONVERTER_CUTS),
)
def test_a_converter_in_a_container_part_ends_the_all(
    node: object, expected: object, values: list[object], version: str
) -> None:
    """The parts before the container render, every accepted value passes, strict refuses."""
    schema = Schema(node)
    document = to_openapi(schema, openapi_version=version)

    assert canonical_openapi(document) == canonical_openapi(expected)
    for value in values:
        if _accepts(schema, value):
            assert _validates(document, version, value), value
    with pytest.raises(probatio.SchemaError, match="a converter after another part"):
        to_openapi(schema, openapi_version=version, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            All([probatio.Coerce(int)], [int]),
            {"type": "array", "items": {"type": "integer"}},
        ),
        (
            All([probatio.Coerce(int)], probatio.Length(min=1)),
            {"type": "array", "items": {"type": "integer"}, "minItems": 1},
        ),
    ],
    ids=["list before a list", "list before a length"],
)
def test_a_container_converting_first_renders_its_target(
    node: object, expected: object, version: str
) -> None:
    """A first container whose items convert first renders its target and what follows."""
    assert to_openapi(Schema(node), openapi_version=version, strict=True) == expected


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            All(_passes_on, [probatio.Coerce(int)]),
            {"type": "array", "items": {"type": "integer"}},
        ),
        (
            All(_passes_on, [Schema({"x": probatio.Coerce(int)})]),
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"x": {"type": "integer"}},
                    "additionalProperties": False,
                },
            },
        ),
        (All(_passes_on, probatio.Coerce(int)), {"type": "integer"}),
    ],
    ids=["list after a callable", "nested Schema after a callable", "bare"],
)
def test_a_converter_after_an_unknown_callable_still_sees_the_input(
    node: object, expected: object, version: str
) -> None:
    """A callable taken to pass its value on describes nothing, so nothing is cut."""
    document = to_openapi(Schema(node), openapi_version=version, strict=True)

    assert document == expected


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True])
def test_a_custom_answer_for_a_converter_in_a_container_stays(
    version: str, *, strict: bool
) -> None:
    """A claimed converter inside a container part is the caller's, asked once."""
    serializer, offered = _digits_serializer()

    document = to_openapi(
        Schema(All([str], [probatio.Coerce(int)])),
        openapi_version=version,
        custom_serializer=serializer,
        strict=strict,
    )

    assert document == {
        "allOf": [
            {"type": "array", "items": {"type": "string"}},
            {"type": "array", "items": {"type": "string", "pattern": "^[0-9]+$"}},
        ]
    }
    assert _offered_once(offered)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (
            All(str, All(object, probatio.Coerce(int))),
            {"type": "string", "pattern": "^[0-9]+$"},
        ),
        (
            All([str], [All(All(), probatio.Coerce(int))]),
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
    node: object, expected: object, version: str, *, strict: bool
) -> None:
    """A claimed converter a nested All would cut is the caller's, asked once."""
    serializer, offered = _digits_serializer()

    document = to_openapi(
        Schema(node),
        openapi_version=version,
        custom_serializer=serializer,
        strict=strict,
    )

    assert document == expected
    assert _offered_once(offered)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_converter_after_a_bound_at_the_root_renders_its_target(version: str) -> None:
    """A bare length bound describes nothing, so the converter after it still sees the input."""
    schema = Schema(All(probatio.Length(), probatio.Coerce(int)))

    assert to_openapi(schema, openapi_version=version, strict=True) == {
        "type": "integer"
    }


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
@pytest.mark.parametrize("strict", [False, True])
def test_a_converter_under_a_forbidden_key_is_never_reached(
    version: str, *, strict: bool
) -> None:
    """The value of a forbidden key is never validated, so it cuts nothing."""
    schema = Schema(All(dict, {probatio.Forbidden("x"): probatio.Coerce(int)}))
    document = to_openapi(schema, openapi_version=version, strict=strict)

    forbidden = {"not": {}} if version == "3.0" else False
    assert document == {
        "type": "object",
        "properties": {"x": forbidden},
        "additionalProperties": False,
    }
    for value in ({}, {"x": "8"}, {"y": 1}):
        assert _validates(document, version, value) is _accepts(schema, value), value
