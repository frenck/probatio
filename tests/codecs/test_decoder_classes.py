"""Every validator ``from_json_schema`` builds, back out through every encoder.

The decoder reads some keywords into validators of its own (``_JsonEnum``,
``_WhenType``, ``_ContainsCount``, and so on), since no public validator has
their JSON semantics. A document read back in has to go out again with those
keywords, through ``to_json_schema`` and through ``to_openapi`` on both
versions. Each case here decodes one document and pins its rendering per
encoder, and the completeness test fails for a decoder class no case covers.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any

import jsonschema
import pytest

import probatio.codecs.jsonschema._nodes as decoder_module
from probatio import (
    All,
    EnsureList,
    In,
    Invalid,
    Schema,
    SchemaError,
    from_json_schema,
    from_openapi,
)
from probatio.codecs._shared import decoded_renderer
from probatio.codecs.jsonschema import to_json_schema
from probatio.codecs.jsonschema._encode import _JSON_SCHEMA_DIALECT
from probatio.codecs.jsonschema._nodes import (
    _ContainsCount,
    _DeferredRef,
    _JsonConst,
    _Not,
    _WhenType,
)
from probatio.codecs.openapi import to_openapi

# Probe values every case is checked against: one of each JSON type, the
# booleans and integral floats Python and JSON disagree on, and arrays with
# repeated or mixed items.
_BATTERY: list[Any] = [
    None,
    True,
    False,
    0,
    1,
    3,
    1.0,
    2.5,
    "",
    "a",
    "ab",
    [],
    [1],
    [1, 1],
    [1, "a"],
    [1, 2],
    {},
    {"a": 1},
]


@dataclass
class Case:
    """One decoded document and what each encoder renders it as."""

    document: dict[str, Any]
    covers: type
    json_schema: dict[str, Any]
    openapi_30: dict[str, Any]
    openapi_31: dict[str, Any]
    # OpenAPI 3.0 has no keyword for this one, so its rendering is wider than
    # the schema and strict mode refuses it.
    lossy_30: bool = False
    probes: list[Any] = field(default_factory=list)


_CASES: dict[str, Case] = {
    "date-time": Case(
        {"type": "string", "format": "date-time"},
        decoder_module._JsonDateTime,
        {"type": "string", "format": "date-time"},
        {"type": "string", "format": "date-time"},
        {"type": "string", "format": "date-time"},
        probes=["2024-01-01T00:00:00Z", "2024-01-01"],
    ),
    "time": Case(
        {"type": "string", "format": "time"},
        decoder_module._JsonTime,
        {"type": "string", "format": "time"},
        {"type": "string", "format": "time"},
        {"type": "string", "format": "time"},
        probes=["14:30:00Z", "14:30"],
    ),
    "integer": Case(
        {"type": "integer"},
        decoder_module._JsonNumberType,
        {"type": "integer"},
        {"type": "integer"},
        {"type": "integer"},
    ),
    "const": Case(
        {"const": 3},
        _JsonConst,
        {"const": 3},
        {"type": "integer", "enum": [3]},
        {"const": 3},
    ),
    "enum": Case(
        {"enum": [1, True, "a"]},
        decoder_module._JsonEnum,
        {"enum": [1, True, "a"]},
        {"enum": [1, True, "a"]},
        {"enum": [1, True, "a"]},
    ),
    "enum with null": Case(
        {"enum": [1, None]},
        decoder_module._JsonEnum,
        {"enum": [1, None]},
        {"type": "integer", "enum": [1, None], "nullable": True},
        {"type": ["integer", "null"], "enum": [1, None]},
    ),
    "not": Case(
        {"not": {"type": "string"}},
        _Not,
        {"not": {"type": "string"}},
        {"not": {"type": "string"}},
        {"not": {"type": "string"}},
    ),
    "pattern": Case(
        {"type": "string", "pattern": "a"},
        decoder_module._JsonPattern,
        {"type": "string", "pattern": "a"},
        {"type": "string", "pattern": "a"},
        {"type": "string", "pattern": "a"},
        probes=["ba", "b"],
    ),
    "uniqueItems": Case(
        {"uniqueItems": True},
        decoder_module._JsonUnique,
        {"uniqueItems": True},
        {"uniqueItems": True},
        {"uniqueItems": True},
        probes=[[1, True], [[1], [1]]],
    ),
    "prefixItems": Case(
        {"type": "array", "prefixItems": [{"type": "integer"}], "items": False},
        decoder_module._JsonPrefixItems,
        {"type": "array", "items": False, "prefixItems": [{"type": "integer"}]},
        {"type": "array", "maxItems": 1, "items": {}},
        {"type": "array", "items": False, "prefixItems": [{"type": "integer"}]},
        lossy_30=True,
    ),
    "prefixItems with a tail": Case(
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}],
            "items": {"type": "string"},
            "maxItems": 3,
        },
        decoder_module._JsonPrefixItems,
        {
            "type": "array",
            "items": {"type": "string"},
            "prefixItems": [{"type": "integer"}],
            "maxItems": 3,
        },
        {"type": "array", "maxItems": 3, "items": {}},
        {
            "type": "array",
            "items": {"type": "string"},
            "prefixItems": [{"type": "integer"}],
            "maxItems": 3,
        },
        lossy_30=True,
        probes=[[1, "a", "b"], [1, "a", 2], ["a"], [1, "a", "b", "c"]],
    ),
    "prefixItems with an open tail": Case(
        {"type": "array", "prefixItems": [{"type": "integer"}]},
        decoder_module._JsonPrefixItems,
        {"type": "array", "prefixItems": [{"type": "integer"}]},
        {"type": "array", "items": {}},
        {"type": "array", "prefixItems": [{"type": "integer"}]},
        lossy_30=True,
        probes=[[1, "a", None], ["a", 1]],
    ),
    "fractional multipleOf": Case(
        {"type": "number", "multipleOf": 0.5},
        decoder_module._JsonMultipleOf,
        {"type": "number", "multipleOf": 0.5},
        {"type": "number", "multipleOf": 0.5},
        {"type": "number", "multipleOf": 0.5},
        probes=[0.5, 1.5, 0.25, -2.5],
    ),
    "typeless fractional multipleOf": Case(
        {"multipleOf": 0.25},
        decoder_module._JsonMultipleOf,
        {"multipleOf": 0.25},
        {"multipleOf": 0.25},
        {"multipleOf": 0.25},
        probes=[0.75, 0.3],
    ),
    "typeless minLength": Case(
        {"minLength": 2},
        _WhenType,
        {"minLength": 2},
        {"minLength": 2},
        {"minLength": 2},
    ),
    "typeless pattern": Case(
        {"pattern": "a"},
        _WhenType,
        {"pattern": "a"},
        {"pattern": "a"},
        {"pattern": "a"},
    ),
    "typeless minimum in items": Case(
        {"type": "array", "items": {"minimum": 1}},
        _WhenType,
        {"type": "array", "items": {"minimum": 1}},
        {"type": "array", "items": {"minimum": 1}},
        {"type": "array", "items": {"minimum": 1}},
        probes=[[0], ["a", 2]],
    ),
    "typeless keywords of two types": Case(
        {"minimum": 1, "maxLength": 2},
        _WhenType,
        {"minimum": 1, "maxLength": 2},
        {"minimum": 1, "maxLength": 2},
        {"minimum": 1, "maxLength": 2},
        probes=["abc", 0, [1, 2, 3]],
    ),
    "minContains": Case(
        {"type": "array", "contains": {"type": "integer"}, "minContains": 2},
        _ContainsCount,
        {
            "contains": {"type": "integer"},
            "minContains": 2,
            "type": "array",
            "items": {},
        },
        {"type": "array", "items": {}},
        {
            "contains": {"type": "integer"},
            "minContains": 2,
            "type": "array",
            "items": {},
        },
        lossy_30=True,
    ),
    "maxContains": Case(
        {"type": "array", "contains": {"type": "integer"}, "maxContains": 1},
        _ContainsCount,
        {
            "contains": {"type": "integer"},
            "maxContains": 1,
            "type": "array",
            "items": {},
        },
        {"type": "array", "items": {}},
        {
            "contains": {"type": "integer"},
            "maxContains": 1,
            "type": "array",
            "items": {},
        },
        lossy_30=True,
    ),
}

# A decoder class no case covers, and why. Keep this short: a new decoder class
# belongs in ``_CASES``.
_NOT_COVERED = {
    # A ``$ref`` is no keyword of its own: ``to_json_schema`` writes it back as a
    # reference to a definition under ``$defs`` (see ``hoisted_reference``), and
    # ``to_openapi`` still renders it open, so no shared renderer has it.
    _DeferredRef,
}


def _decoder_classes() -> set[type]:
    """Every validator class the decoder module defines: those with a ``__call__``."""
    return {
        member
        for member in vars(decoder_module).values()
        if inspect.isclass(member)
        and member.__module__ == decoder_module.__name__
        and "__call__" in vars(member)
    }


def _classes_in(node: Any) -> set[type]:
    """Collect the classes of every node in a decoded schema, walking its children."""
    found = {type(node)}
    children: list[Any] = []
    if isinstance(node, Schema):
        children.append(node.schema)
    elif isinstance(node, list | tuple):
        children.extend(node)
    elif isinstance(node, dict):
        children.extend(node.values())
    for attribute in ("validators", "subschema", "item"):
        child = getattr(node, attribute, None)
        if isinstance(child, list | tuple):
            children.extend(child)
        elif child is not None:
            children.append(child)

    for child in children:
        found |= _classes_in(child)

    return found


def _accepts(schema: Schema, value: Any) -> bool:
    """Whether the schema accepts the value."""
    try:
        schema(value)
    except Invalid:
        return False

    return True


def _document_accepts(document: dict[str, Any], value: Any) -> bool:
    """Whether a Draft 2020-12 validator, formats asserted, accepts the value."""
    validator = jsonschema.Draft202012Validator(
        document, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )
    return validator.is_valid(value)


def test_every_decoder_class_has_a_case() -> None:
    """Each validator class the decoder builds is covered by a case, or listed out."""
    covered = {case.covers for case in _CASES.values()}

    assert _decoder_classes() - _NOT_COVERED == covered


def test_every_decoder_class_renders_through_one_shared_renderer() -> None:
    """Both encoders find each decoder class in the one table ``_shared`` keeps."""
    for decoder_class in _decoder_classes() - _NOT_COVERED:
        assert decoded_renderer(object.__new__(decoder_class)) is not None

    assert decoded_renderer(_DeferredRef("#")) is None


def test_the_multiple_of_renderer_says_what_the_bounds_path_does() -> None:
    """Rendered on its own, a fractional multipleOf reads as the encoders write it."""
    node = decoder_module._JsonMultipleOf(0.5)
    renderer = decoded_renderer(node)

    assert renderer is not None
    assert renderer(node, _JSON_SCHEMA_DIALECT) == to_json_schema(Schema(node))
    assert renderer(node, _JSON_SCHEMA_DIALECT) == to_openapi(Schema(node))


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_decoded_pattern_renders_alike_in_every_encoder(version: str) -> None:
    """The pattern check rejects a non-string, so every encoder keeps the type."""
    schema = Schema(decoder_module._JsonPattern("a"))
    expected = {"type": "string", "pattern": "a"}

    assert to_json_schema(schema) == expected
    assert to_openapi(schema, openapi_version=version) == expected


@pytest.mark.parametrize("name", _CASES)
def test_the_case_decodes_to_its_class(name: str) -> None:
    """The document of a case really decodes to the class it claims to cover."""
    case = _CASES[name]

    assert case.covers in _classes_in(from_json_schema(case.document))


@pytest.mark.parametrize("name", _CASES)
def test_to_json_schema_renders_the_keyword(name: str) -> None:
    """``to_json_schema`` re-emits the decoded keyword, exactly and under strict."""
    case = _CASES[name]
    schema = from_json_schema(case.document)

    assert to_json_schema(schema) == case.json_schema
    assert to_json_schema(schema, strict=True) == case.json_schema


@pytest.mark.parametrize("name", _CASES)
def test_to_openapi_31_renders_the_keyword(name: str) -> None:
    """``to_openapi`` on 3.1 re-emits the decoded keyword, exactly and under strict."""
    case = _CASES[name]
    schema = from_json_schema(case.document)

    assert to_openapi(schema, openapi_version="3.1.0") == case.openapi_31
    strict = to_openapi(schema, openapi_version="3.1.0", strict=True)
    assert strict == case.openapi_31


@pytest.mark.parametrize("name", _CASES)
def test_to_openapi_30_renders_the_keyword(name: str) -> None:
    """``to_openapi`` on 3.0 re-emits the keyword, or reports what 3.0 cannot carry."""
    case = _CASES[name]
    schema = from_json_schema(case.document)

    assert to_openapi(schema, openapi_version="3.0") == case.openapi_30
    if case.lossy_30:
        with pytest.raises(SchemaError, match=r"OpenAPI 3\.0"):
            to_openapi(schema, openapi_version="3.0", strict=True)
    else:
        strict = to_openapi(schema, openapi_version="3.0", strict=True)
        assert strict == case.openapi_30


@pytest.mark.parametrize("name", _CASES)
def test_the_documents_accept_what_the_schema_accepts(name: str) -> None:
    """The JSON Schema and OpenAPI 3.1 documents agree with the schema on every probe."""
    case = _CASES[name]
    schema = from_json_schema(case.document)

    for document in (case.json_schema, case.openapi_31):
        for value in [*_BATTERY, *case.probes]:
            assert _document_accepts(document, value) == _accepts(schema, value), value


def _opaque(value: Any) -> Any:
    """Return the value: a callable with no hint, which no document can describe."""
    return value


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_a_not_over_a_wider_subschema_opens(version: str) -> None:
    """A negation of a widened subschema would narrow, so it opens instead."""
    schema = Schema(_Not(_opaque))

    assert to_openapi(schema, openapi_version=version) == {}
    # Strict refuses the inner widening before the negation gets to open.
    with pytest.raises(SchemaError, match="_opaque"):
        to_openapi(schema, openapi_version=version, strict=True)


def test_a_not_over_null_opens_on_openapi_30() -> None:
    """3.0 spells null as a nullable object, so negating it would reject objects."""
    schema = from_json_schema({"not": {"type": "null"}})

    assert to_openapi(schema, openapi_version="3.0") == {}
    assert to_openapi(schema, openapi_version="3.1.0") == {"not": {"type": "null"}}


def test_a_max_contains_over_a_wider_item_is_left_out() -> None:
    """A wider item schema matches more items, so ``maxContains`` is dropped."""
    schema = Schema(_ContainsCount(_opaque, 1, 1))

    assert to_openapi(schema, openapi_version="3.1.0") == {"contains": {}}
    with pytest.raises(SchemaError, match="_opaque"):
        to_openapi(schema, openapi_version="3.1.0", strict=True)


def test_a_const_with_no_json_form_opens_on_openapi_31() -> None:
    """A const value no JSON document can hold renders open, and strict refuses it."""
    schema = Schema(_JsonConst(float("inf")))

    assert to_openapi(schema, openapi_version="3.1.0") == {}
    with pytest.raises(SchemaError, match="const value with no OpenAPI form"):
        to_openapi(schema, openapi_version="3.1.0", strict=True)


def test_typeless_keywords_that_disagree_keep_their_own_branches() -> None:
    """Two type-scoped parts with the same keyword stay apart under ``allOf``."""
    document = {"allOf": [{"minLength": 2}, {"minLength": 3}]}
    schema = from_json_schema(document)

    for version in ("3.0", "3.1.0"):
        assert to_openapi(schema, openapi_version=version, strict=True) == document


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_scoped_contents_that_hold_for_every_type_let_other_types_past(
    version: str,
) -> None:
    """An enum under a type scope cannot lose its type, so other types pass explicitly."""
    schema = Schema(_WhenType(str, In(["a"])))
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert document == {
        "anyOf": [{"not": {"type": "string"}}, {"type": "string", "enum": ["a"]}]
    }
    for value in (1, "a", "b", None):
        assert _document_accepts(document, value) == _accepts(schema, value)


def test_to_json_schema_lets_other_types_past_scoped_contents_too() -> None:
    """``to_json_schema`` shares the rule: an untyped ``enum`` would reject a number."""
    schema = Schema(_WhenType(str, In(["a"])))
    document = to_json_schema(schema, strict=True)

    assert document == {"anyOf": [{"not": {"type": "string"}}, {"enum": ["a"]}]}
    for value in (1, "a", "b", None):
        assert _document_accepts(document, value) == _accepts(schema, value)


def test_json_unequal_enum_branches_both_stay() -> None:
    """``1`` and ``true`` are two JSON values, so merging the branches keeps both."""
    schema = from_json_schema({"anyOf": [{"enum": [1, "a"]}, {"enum": [True, "a"]}]})

    assert to_openapi(schema, strict=True) == {"enum": [1, "a", True]}


@pytest.mark.parametrize(
    "decoded", [{"contains": {"const": 1}}, {"minItems": 2}, {"minLength": 2}]
)
def test_scoped_keywords_after_a_leading_ensure_list_are_left_out(
    decoded: dict[str, Any],
) -> None:
    """The schema checks them on the wrapped list, so they cannot sit beside the scalar."""
    schema = Schema(All(EnsureList(), from_json_schema(decoded), [int]))
    document = to_openapi(schema, openapi_version="3.1.0")

    assert document == {
        "anyOf": [
            {"type": "integer"},
            {"type": "null"},
            {"type": "array", "items": {"type": "integer"}},
        ]
    }
    with pytest.raises(SchemaError, match="leading EnsureList"):
        to_openapi(schema, openapi_version="3.1.0", strict=True)


def _openapi_accepts(document: dict[str, Any], value: Any, version: str) -> bool:
    """Whether an OpenAPI document accepts a value, read with its version's draft."""
    validator = (
        jsonschema.Draft4Validator
        if version == "3.0"
        else jsonschema.Draft202012Validator
    )
    return bool(validator(document).is_valid(value))


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_enum_branches_merge_only_when_the_rest_agrees(version: str) -> None:
    """Under one branch's ``minimum``, the other branch's enum would no longer pass."""
    schema = from_json_schema(
        {"anyOf": [{"enum": [1, 2], "minimum": 2}, {"enum": [0]}]}
    )
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert schema(0) == 0
    assert _openapi_accepts(document, 0, version)
    assert not _openapi_accepts(document, 1, version)


def test_a_not_over_a_nullable_union_opens_on_openapi_30() -> None:
    """3.0 admits null as a nullable object, which a negation would turn into a rejection."""
    schema = from_openapi(
        {"not": {"nullable": True, "anyOf": [{"type": "string"}, {"type": "integer"}]}}
    )

    assert schema({}) == {}
    assert to_openapi(schema) == {}
    with pytest.raises(SchemaError):
        to_openapi(schema, strict=True)


@pytest.mark.parametrize("version", ["3.0", "3.1.0"])
def test_literal_data_that_looks_like_a_schema_stays_as_written(version: str) -> None:
    """A ``const`` holding ``nullable`` is a value to match, not a schema to rewrite."""
    literal = {"nullable": True, "n": 1}
    schema = from_json_schema({"const": literal})
    document = to_openapi(schema, openapi_version=version, strict=True)

    assert schema(literal) == literal
    assert _openapi_accepts(document, literal, version)
    assert not _openapi_accepts(document, {"n": 1}, version)


def test_a_property_named_like_a_literal_keyword_still_admits_null() -> None:
    """Under ``properties`` the names are names, so ``enum`` there holds a schema."""
    from probatio import Maybe  # noqa: PLC0415

    document = to_openapi(Schema({"enum": Maybe(int)}), openapi_version="3.1.0")

    assert _openapi_accepts(document, {"enum": None}, "3.1.0")


def test_an_any_of_with_keywords_beside_it_is_not_flattened() -> None:
    """A keyword beside a nested ``anyOf`` holds for each of its branches."""
    schema = from_json_schema(
        {
            "anyOf": [
                {"minimum": 1, "required": ["a"], "additionalProperties": False},
                {"const": True},
            ]
        }
    )
    document = to_openapi(schema, openapi_version="3.1.0", strict=True)

    with pytest.raises(Invalid):
        schema(0)
    assert not _openapi_accepts(document, 0, "3.1.0")
    assert _openapi_accepts(document, 1, "3.1.0")


@pytest.mark.parametrize("lead", [False, True], ids=["plain", "after_ensure_list"])
@pytest.mark.parametrize(
    ("decoded", "other", "accepted"),
    [
        pytest.param({"minLength": 2}, [int], [1], id="min_length_beside_a_list"),
        pytest.param({"maxLength": 1}, [int], [1, 2], id="max_length_beside_a_list"),
        pytest.param({"minLength": 2}, dict, {"a": 1}, id="min_length_beside_a_dict"),
    ],
)
def test_a_decoded_length_is_not_moved_onto_another_type(
    decoded: dict[str, Any], other: Any, accepted: Any, *, lead: bool
) -> None:
    """A typeless ``minLength`` counts characters, never items or properties.

    After a leading ``EnsureList`` the forms it wraps cannot be told apart from a
    string keyword beside the list, so the document opens there and strict mode
    says so. Either way it never rejects what the schema accepts.
    """
    if lead and other is dict:
        pytest.skip("EnsureList wraps into a list, which a dict part rejects")
    parts = [EnsureList()] if lead else []
    schema = Schema(All(*parts, from_json_schema(decoded), other))
    document = to_json_schema(schema)

    assert schema(accepted) == accepted
    assert jsonschema.Draft202012Validator(document).is_valid(accepted)
    if lead:
        with pytest.raises(SchemaError, match="leading EnsureList"):
            to_json_schema(schema, strict=True)
    else:
        assert to_json_schema(schema, strict=True) == document


def test_a_length_moved_onto_the_array_survives_a_disagreeing_scoped_keyword() -> None:
    """The fallback keeps the retargeted ``minItems: 2``, so ``[1]`` stays out."""
    from probatio import Length  # noqa: PLC0415

    schema = Schema(All(list, Length(min=2), from_json_schema({"minItems": 1})))
    document = to_json_schema(schema, strict=True)

    with pytest.raises(Invalid):
        schema([1])
    assert not jsonschema.Draft202012Validator(document).is_valid([1])
    assert jsonschema.Draft202012Validator(document).is_valid([1, 2])


@pytest.mark.parametrize(
    "decoded",
    [
        pytest.param({"minLength": 2, "minimum": 0}, id="scoped_only"),
        pytest.param({"const": [1], "minLength": 2}, id="beside_a_const"),
        pytest.param({"uniqueItems": True, "minLength": 2}, id="beside_unique_items"),
    ],
)
def test_a_decoded_document_with_several_keywords_stays_scoped(
    decoded: dict[str, Any],
) -> None:
    """What was scoped in its inner All stays scoped, so no outer All retargets it."""
    schema = Schema(All(from_json_schema(decoded), [int]))
    document = to_json_schema(schema, strict=True)

    assert schema([1]) == [1]
    assert jsonschema.Draft202012Validator(document).is_valid([1])


def test_a_length_around_a_nested_scoped_all_is_still_retargeted() -> None:
    """The inner scoped ``minLength`` and the outer ``Length`` do not collide."""
    from probatio import Length  # noqa: PLC0415

    schema = Schema(All(All(from_json_schema({"minLength": 2}), list), Length(min=1)))
    document = to_json_schema(schema, strict=True)

    with pytest.raises(Invalid):
        schema([])
    assert not jsonschema.Draft202012Validator(document).is_valid([])
    assert jsonschema.Draft202012Validator(document).is_valid([1])


@pytest.mark.parametrize(
    "decoded",
    [
        pytest.param({"minLength": 2}, id="disagreeing_bound"),
        pytest.param({"maxItems": 2, "minLength": 1}, id="equal_bound"),
    ],
)
def test_a_length_beside_a_decoded_length_is_retargeted_by_the_outer_all(
    decoded: dict[str, Any],
) -> None:
    """The ``Length`` bound stays reachable for an outer All that learns the type."""
    from probatio import Length  # noqa: PLC0415

    schema = Schema(All(All(from_json_schema(decoded), Length(min=1)), [int]))
    document = to_json_schema(schema, strict=True)

    with pytest.raises(Invalid):
        schema([])
    assert not jsonschema.Draft202012Validator(document).is_valid([])
    assert jsonschema.Draft202012Validator(document).is_valid([1])


@pytest.mark.parametrize("typed", [False, True], ids=["untyped", "in_a_list_all"])
def test_scoped_keywords_that_disagree_twice_keep_every_branch(*, typed: bool) -> None:
    """The second conflict joins the ``allOf``, and the ``Length`` bound stays on top."""
    from probatio import Length  # noqa: PLC0415

    inner = All(Length(min=1), from_json_schema({"minLength": 2}))
    middle = All(inner, from_json_schema({"minLength": 3}))
    schema = Schema(All(middle, [int]) if typed else middle)
    document = to_json_schema(schema, strict=True)
    validator = jsonschema.Draft202012Validator(document)

    # Untyped, strings only: a Length with no typed part renders string bounds
    # alone, which lets other types through (a separate, older gap).
    values = ([], [1], [1, 2]) if typed else ("a", "ab", "abc")
    for value in values:
        try:
            schema(value)
            accepted = True
        except Invalid:
            accepted = False
        assert validator.is_valid(value) == accepted, value


class _Guarded(type):
    """A metaclass that refuses to show a class's MRO."""

    def __getattribute__(cls, name: str) -> object:
        """Raise for the MRO, which a naive class lookup would read."""
        if name == "__mro__":
            message = "not for you"
            raise RuntimeError(message)

        return super().__getattribute__(name)


class _Unhashable(type):
    """A metaclass whose classes cannot be hashed."""

    __hash__ = None  # type: ignore[assignment]


class _GuardedCallable(metaclass=_Guarded):
    """A plain callable whose metaclass hides the MRO."""

    def __call__(self, value: object) -> object:
        """Hand the value back."""
        return value


class _UnhashableCallable(metaclass=_Unhashable):
    """A plain callable whose class cannot be a dictionary key."""

    def __call__(self, value: object) -> object:
        """Hand the value back."""
        return value


@pytest.mark.parametrize("callable_class", [_GuardedCallable, _UnhashableCallable])
def test_the_renderer_lookup_runs_no_metaclass_hook(callable_class: type) -> None:
    """A caller's callable is looked up without its metaclass's hooks or hash."""
    assert decoded_renderer(callable_class()) is None
