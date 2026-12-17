"""Property-based tests for the JSON Schema codec (no external oracle).

JSON Schema is probatio's own dialect, so these are properties rather than a
differential: ``to_json_schema`` never crashes and always yields a dict;
``from_json_schema`` turns that back into a working validator; and the
encode/decode round trip reaches a fixed point, *behavioral* and *structural*.
The first round trip can be lossy (``Coerce(int)`` becomes a plain ``int`` check;
JSON Schema "number" decodes to an int-or-float validator), but once
round-tripped, validating again must not change which inputs are accepted or how
they are normalized, and encoding again must produce the same document.
"""

from __future__ import annotations

from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from openapi_schema_validator import OAS30Validator, OAS31Validator

import probatio
from tests import strategies

_VALIDATORS = {"3.0": OAS30Validator, "3.1.0": OAS31Validator}


def _outcome(schema: Any, value: Any) -> Any:
    """Validate, reducing to a comparable ("ok", result) or ("err",)."""
    try:
        return ("ok", schema(value))
    except probatio.Invalid:
        return ("err",)


@given(spec=strategies.specs(), value=strategies.data())
@settings(
    max_examples=400, derandomize=True, suppress_health_check=[HealthCheck.too_slow]
)
def test_json_schema_roundtrip_is_stable_and_robust(spec: Any, value: Any) -> None:
    """to_json_schema/from_json_schema never crash and the round trip is a fixpoint."""
    schema = probatio.Schema(strategies.build(spec, probatio))

    first = probatio.to_json_schema(schema)
    assert isinstance(first, dict)

    once = probatio.from_json_schema(first)
    twice = probatio.from_json_schema(probatio.to_json_schema(once))

    # Both round-tripped schemas only ever raise Invalid, and they agree on the
    # outcome for the same input: the round trip has reached a behavioral fixpoint.
    assert _outcome(once, value) == _outcome(twice, value)

    # And a structural one: the document a round-tripped schema renders to is the
    # document it was decoded from. Behavior alone cannot see a document that
    # grows a nesting level per trip, or flips between two spellings of the same
    # thing, while validating exactly the same either way.
    assert probatio.to_json_schema(once) == probatio.to_json_schema(twice)


# How many definitions a generated document carries. A few is enough for chains,
# mutual recursion and a definition only a widened branch refers to.
_DEFINITIONS = 4


def _leaf_schemas() -> st.SearchStrategy[dict[str, Any]]:
    """The leaves of a generated document: plain types, one that widens, an enum."""
    return st.sampled_from(
        [
            {"type": "integer"},
            {"type": "string"},
            {"type": "string", "minLength": 1},
            {"type": "null"},
            # A format renders wider than its validator, which opens a ``not``
            # around it: the way a hoisted definition used to be left behind.
            {"type": "string", "format": "email"},
            {"enum": ["a", "b"]},
        ]
    )


def _subschemas(
    leaves: st.SearchStrategy[dict[str, Any]],
) -> st.SearchStrategy[dict[str, Any]]:
    """Schemas built from ``leaves`` with the keywords a reference sits under."""
    return st.recursive(
        leaves,
        lambda children: st.one_of(
            st.dictionaries(st.sampled_from(["a", "b"]), children, max_size=2).map(
                lambda properties: {"type": "object", "properties": properties}
            ),
            children.map(lambda items: {"type": "array", "items": items}),
            children.map(lambda negated: {"not": negated}),
            st.lists(children, min_size=1, max_size=2).map(
                lambda branches: {"anyOf": branches}
            ),
            st.lists(children, min_size=1, max_size=2).map(
                lambda branches: {"oneOf": branches}
            ),
        ),
        max_leaves=5,
    )


def _plain_json(value: Any) -> bool:
    """Whether the value holds no boolean or float, at any depth."""
    if isinstance(value, bool | float):
        return False
    if isinstance(value, list):
        return all(map(_plain_json, value))
    if isinstance(value, dict):
        return all(map(_plain_json, value.values()))
    return True


def _reached(document: Any, definitions: dict[str, Any], prefix: str) -> set[str]:
    """Return the definition names the document refers to, directly or not.

    The document's own ``$defs`` is where the definitions live, not something
    that refers to them, so the walk starts beside it. Starting in it would
    count every definition as reached.
    """
    reached: set[str] = set()
    pending: list[Any] = [
        {key: value for key, value in document.items() if key != "$defs"}
    ]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            pending.extend(node.values())
            name = str(node.get("$ref", "")).removeprefix(prefix)
            if name in definitions and name not in reached:
                reached.add(name)
                pending.append(definitions[name])
    return reached


def test_a_definition_only_its_own_defs_entry_refers_to_is_not_reached() -> None:
    """An orphan that refers to itself is not reached through the ``$defs`` holding it."""
    definitions = {"orphan": {"type": "array", "items": {"$ref": "#/$defs/orphan"}}}
    document = {"type": "integer", "$defs": definitions}

    assert _reached(document, definitions, "#/$defs/") == set()


@st.composite
def _documents_with_references(draw: st.DrawFn) -> dict[str, Any]:
    """A JSON Schema document whose ``$defs`` refer to each other and to themselves.

    A reference may sit anywhere when it points at an earlier definition. One to
    the same or a later one is only drawn under a property or the items of an
    array, so every recursion is guarded by a value to descend into, and the
    validator built from it always ends.
    """
    definitions: dict[str, Any] = {}
    for index in range(_DEFINITIONS):
        # A reference with a keyword beside it is two checks at once, which an
        # OpenAPI 3.0 reader only sees as such when they are kept apart.
        earlier = [
            reference
            for target in range(index)
            for reference in (
                {"$ref": f"#/$defs/d{target}"},
                {"$ref": f"#/$defs/d{target}", "minimum": 0},
            )
        ]
        anywhere = (
            _leaf_schemas() | st.sampled_from(earlier) if earlier else _leaf_schemas()
        )
        guarded = st.sampled_from(
            [
                {"type": "array", "items": {"$ref": f"#/$defs/d{target}"}}
                for target in range(index, _DEFINITIONS)
            ]
        )
        definitions[f"d{index}"] = draw(_subschemas(anywhere | guarded))

    every = [{"$ref": f"#/$defs/d{target}"} for target in range(_DEFINITIONS)]
    root = draw(_subschemas(_leaf_schemas() | st.sampled_from(every)))
    return {**root, "$defs": definitions}


@given(document=_documents_with_references(), value=strategies.data())
@settings(
    max_examples=300, derandomize=True, suppress_health_check=[HealthCheck.too_slow]
)
def test_json_schema_references_reach_a_fixed_point(
    document: dict[str, Any], value: Any
) -> None:
    """A document with references encodes to the same $defs after another trip."""
    # The first trip may be lossy, as in the test above; the fixed point is after
    # it. That trip must leave no definition behind that nothing refers to.
    first = probatio.to_json_schema(probatio.from_json_schema(document))
    definitions = first.get("$defs", {})
    assert _reached(first, definitions, "#/$defs/") == set(definitions)

    once = probatio.from_json_schema(first)
    twice = probatio.from_json_schema(probatio.to_json_schema(once))

    assert _outcome(once, value) == _outcome(twice, value)
    assert probatio.to_json_schema(once) == probatio.to_json_schema(twice)


@given(
    document=_documents_with_references(),
    value=strategies.data(),
    version=st.sampled_from(["3.0", "3.1.0"]),
)
@settings(
    max_examples=300, derandomize=True, suppress_health_check=[HealthCheck.too_slow]
)
def test_openapi_components_reach_a_fixed_point(
    document: dict[str, Any], value: Any, version: str
) -> None:
    """References kept in components decode and encode to the same components."""
    start = probatio.from_json_schema(document)
    first_components: dict[str, Any] = {}
    first = probatio.to_openapi(
        start, components=first_components, openapi_version=version
    )
    # The reference validator resolves the pointers against a document holding
    # the components, the way an OpenAPI document holds them.
    validator = _VALIDATORS[version]({**first, "components": first_components})
    validator.check_schema(validator.schema)
    # Every definition written is one the document reaches: none was left
    # behind by a branch that widened after its reference was rendered.
    schemas = first_components.get("schemas", {})
    assert _reached(first, schemas, "#/components/schemas/") == set(schemas)

    once = probatio.from_openapi(first, components=first_components)
    once_components: dict[str, Any] = {}
    once_document = probatio.to_openapi(
        once, components=once_components, openapi_version=version
    )
    twice = probatio.from_openapi(once_document, components=once_components)
    twice_components: dict[str, Any] = {}
    twice_document = probatio.to_openapi(
        twice, components=twice_components, openapi_version=version
    )

    assert _outcome(once, value) == _outcome(twice, value)
    assert (once_document, once_components) == (twice_document, twice_components)

    # Wider is the allowed direction for a construct with no exact form, narrower
    # never is. A boolean or float would read as one through Python's ``==``.
    if _outcome(start, value)[0] == "ok" and _plain_json(value):
        assert validator.is_valid(value)
