"""OpenAPI codec: ``to_openapi``.

``to_openapi`` renders a schema as an OpenAPI Schema object, matching the output
of voluptuous-openapi's ``convert`` so LLM tool calling and MCP consumers work on
probatio schemas. It supports both OpenAPI 3.0 (``nullable``) and 3.1 (``type:
null``) and takes the same ``custom_serializer`` hook, which returns a dict to
override a node or ``UNSUPPORTED`` to defer.

The shape differs from JSON Schema in small but load-bearing ways (the 3.0/3.1
nullable split, ``required`` always present, ``additionalProperties`` only when
open, ``format`` names, a type fallback for bare numeric/string constraints), so
this is a distinct codec rather than a tweak of ``to_json_schema``.

A Schema object has nowhere to keep definitions of its own. Given an OpenAPI
Components Object, ``to_openapi`` puts what ``to_json_schema`` would hoist into
``$defs`` under ``components/schemas`` instead.
"""

from __future__ import annotations

import contextvars
import itertools
import re
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from inspect import isroutine, signature
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from probatio._engine import ExtraPolicy
    from probatio.codecs._shared import _EncodingState

from probatio.codecs._describe import (
    claimed_on_the_way,
    custom_field,
    describing,
    describing_chain,
    describing_scope,
    description_of,
    encoded_as,
    has_its_own_say,
)
from probatio.codecs._mapping_keys import KeyKind, MappingKey, classify_mapping
from probatio.codecs._shared import (
    COMPONENTS_POINTER,
    MIXED_ITEMS,
    UNIQUE_REASON,
    UNREPRESENTABLE,
    DecodedDialect,
    ExclusiveGroup,
    RawNumber,
    TypeScoped,
    UniqueChain,
    bare_bounds,
    can_hoist,
    compared_members,
    conditional_required_constraint,
    count_polarity_narrowing,
    covers_every_property_name,
    decoded_renderer,
    default_to_schema,
    drop_unfit_default,
    ecma_pattern,
    either,
    encoding_root,
    ensure_list_branches,
    exclusive_constraint,
    first_branch_converting,
    first_part_dropping_keys,
    first_part_reshaping_list,
    follows_a_part,
    forbid_listed_names,
    forbids_every_other_name,
    hoisted_reference,
    hoisted_root,
    hoisted_scope,
    inclusive_constraints,
    inexact_renderings,
    is_bounds_validator,
    is_one_of,
    json_safe,
    key_presence_constraint,
    let_removed_properties_pass_on,
    may_match_a_name,
    member_present,
    members_a_json_value_can_equal,
    membership_normalizes_strings,
    note_cross_type_narrowing,
    note_widening,
    number_type,
    numeric_bounds,
    only_string_members,
    ordered_values,
    overridden_base,
    overridden_call,
    passing_on_is_exact,
    pipeline_parts,
    policy_sees_a_name,
    property_names_for,
    reachable_definitions,
    renamed_references,
    render_self,
    render_typed,
    report_unpaired_values,
    same_up_to_references,
    self_is_document_root,
    settle_bounds,
    single_item_type,
    some_of_as_a_pipeline,
    standalone,
    string_format,
    tagged_format,
    temporal_format,
    widenings,
    with_cross_type_twins,
    wraps_items,
)
from probatio.codecs.jsonschema._decode import component_schemas
from probatio.codecs.jsonschema._nodes import _DeferredRef, _json_equal, _unique_key
from probatio.error import SchemaError
from probatio.markers import (
    Alias,
    Exclusive,
    Forbidden,
    Inclusive,
    Optional,
    Remove,
    Required,
    Self,
    Undefined,
)
from probatio.schema import ALLOW_EXTRA, PREVENT_EXTRA, REMOVE_EXTRA, Schema
from probatio.validators import (
    All,
    AsTimedelta,
    Capitalize,
    Clamp,
    Coerce,
    Contains,
    Duration,
    Email,
    EnsureList,
    Equal,
    ExactSequence,
    FqdnUrl,
    FromEpoch,
    In,
    Literal,
    Lower,
    Match,
    Maybe,
    Msg,
    NotIn,
    Range,
    SomeOf,
    Strip,
    Title,
    Unique,
    Upper,
    Url,
)
from probatio.validators import Any as AnyValidator
from probatio.validators import Union as UnionValidator

_NONE_TYPE = type(None)
# The names ``_definition_name`` generates (see ``_reuse_candidates``).
_GENERATED_NAME = re.compile(r"schema[0-9]+")
_V3_0 = "3.0"
_V3_1 = "3.1.0"
# The only spellings ``to_openapi`` accepts, matching voluptuous-openapi's
# ``OpenApiVersion`` enum. Every version test in this module is an equality check
# against one of these, so an unrecognized string would satisfy none of them and
# render a document that is neither 3.0 nor 3.1: ``"3.1"`` is the natural way to
# get that wrong, hence the explicit hint in the error.
_VERSIONS = (_V3_0, _V3_1)

_OPENAPI_TYPES: dict[type, str] = {
    bool: "boolean",
    int: "integer",
    float: "number",
    str: "string",
}
# The identity-comparable validators that render as a bare ``format``. The name
# matches voluptuous-openapi, which uses the validator's lower-cased name.
_OPENAPI_FORMATS: dict[Any, str] = {
    Lower: "lower",
    Upper: "upper",
    Capitalize: "capitalize",
    Title: "title",
    Strip: "strip",
    Email: "email",
    Url: "url",
    FqdnUrl: "fqdnurl",
}
_OPEN_OBJECT: dict[str, Any] = {"type": "object", "additionalProperties": True}
# The schema no value satisfies, spelled with the keywords OpenAPI 3.0 has.
_NOTHING: dict[str, Any] = {"not": {}}


# Whether the active ``to_openapi`` call raises on a construct with no OpenAPI
# form instead of widening it to an open schema. A ``ContextVar`` carries the flag
# to every node without threading a third argument through the recursive encoder;
# ``to_openapi`` sets it on entry and resets it on exit.
_STRICT: contextvars.ContextVar[bool] = contextvars.ContextVar("_STRICT", default=False)


def _open(reason: str) -> dict[str, Any]:
    """Render an open schema for a construct with no OpenAPI form.

    In strict mode the silent widening is an error (the construct's constraint
    would be dropped); otherwise it widens to accept-anything, the default
    best-effort behavior. Mirrors ``to_json_schema``'s ``_open``.
    """
    if _STRICT.get():
        message = (
            f"to_openapi cannot represent {reason}; it would widen to an open "
            "schema (pass strict=False to allow it)"
        )
        raise SchemaError(message)

    note_widening()
    return {}


def _imprecise(reason: str) -> None:
    """Report a rendering that is kept but says a little more than the schema.

    Unlike ``_open`` nothing is dropped and no widening to an open schema
    happens; the document stands, one shade looser than what it describes.
    Strict mode refuses it all the same, since a caller asking for strict wants
    the document to be exact.
    """
    if not _STRICT.get():
        note_widening()
        return

    message = (
        f"to_openapi cannot represent {reason} exactly; the rendering is wider "
        "than the schema (pass strict=False to allow it)"
    )
    raise SchemaError(message)


def to_openapi(
    schema: Any,
    *,
    components: dict[str, Any] | None = None,
    custom_serializer: Any = None,
    openapi_version: str = _V3_0,
    strict: bool = False,
) -> dict[str, Any]:
    """Render a schema as an OpenAPI Schema object.

    ``openapi_version`` is ``"3.0"`` (the default, emitting ``nullable``) or
    ``"3.1.0"`` (emitting ``type: null``); any other value raises ``ValueError``,
    since a string matching neither would otherwise render a document that is
    neither. ``custom_serializer`` is called first
    for each node and may return a dict to override the default, or ``UNSUPPORTED``
    to defer.

    The document describes the values to send, as ``to_json_schema`` does: a
    validator that converts to a JSON type renders that type, and one that
    parses into a Python object renders the form it reads, so a value the
    schema only accepts by converting it may not pass the document.

    ``components`` is an OpenAPI Components Object (``{"schemas": {...}}``) to
    put shared definitions in. A Schema object has no place of its own for
    them, so without it a ``$ref`` read in by ``from_json_schema`` or
    ``from_openapi``, and a ``Self`` inside a nested ``Schema``, render open.
    With it, each target is written to ``components["schemas"]`` once and
    referenced as ``#/components/schemas/<name>``, keeping the name it was
    decoded with where it had one. An entry already there is never replaced:
    one that is the same is reused, and a different one makes the new
    definition take another name. A ``Self`` at the top refers to the whole
    schema, which then goes into the components as well, since ``#`` points at
    the OpenAPI document rather than at the schema. Nothing is written when the
    call raises.

    By default a construct with no OpenAPI form widens to an open schema (``{}``).
    With ``strict=True`` such a construct raises ``SchemaError`` instead, so a
    lossy conversion is caught rather than silently accepted, the same as
    ``to_json_schema``.

    A raw schema that references itself (a dict holding itself as a value) has no
    finite rendering, so the runaway recursion is reported as a clean
    ``SchemaError`` rather than a bare ``RecursionError``.
    """
    if openapi_version not in _VERSIONS:
        accepted = ", ".join(repr(version) for version in _VERSIONS)
        message = (
            f"unknown openapi_version {openapi_version!r}; expected one of "
            f"{accepted} (OpenAPI 3.1 is spelled '3.1.0')"
        )
        raise ValueError(message)

    existing = component_schemas(components)
    token = _STRICT.set(strict)
    try:
        with (
            describing_scope(custom_serializer),
            encoding_root(
                schema,
                pointer=None if existing is None else COMPONENTS_POINTER,
                reserved=existing or (),
                # Only 3.0 admits null by widening (a nullable object), which a
                # ``not`` or ``oneOf`` around a reference has to know of while it
                # renders. On 3.1 null is a ``type`` entry that widens nothing, and
                # a list-valued ``type`` would only trip a merge, so the final pass
                # does it there.
                finish=(
                    partial(_admit_null, version=openapi_version)
                    if openapi_version == _V3_0
                    else None
                ),
            ) as state,
        ):
            rendered = hoisted_root(
                state, _oa(schema, custom_serializer, openapi_version)
            )
            # Still inside the encoding: the passes below count what they
            # widen, and that is about this document alone, not about a call
            # around it that a custom serializer made this one from.
            document = _finished(rendered, openapi_version)
            if components is not None:
                document = _with_components(
                    document, state, components, openapi_version
                )
    except RecursionError as exc:
        message = (
            "schema is too deeply nested or references itself; use the Self "
            "marker for a recursive schema"
        )
        raise SchemaError(message) from exc
    finally:
        _STRICT.reset(token)

    return cast("dict[str, Any]", document)


def _with_components(
    document: Any,
    state: _EncodingState,
    components: dict[str, Any],
    version: str,
) -> Any:
    """Write the hoisted definitions into the components, and refer to them.

    The entries are read again here rather than at the start: a custom
    serializer may have changed them while the schema was rendered, and what
    is reused or kept alive has to be what is there now.
    """
    finished = {
        name: _finished(body, version) for name, body in state.definitions.items()
    }
    existing = component_schemas(components) or {}

    # A definition that came out the same as an entry already there is that
    # entry: refer to it, and add nothing.
    reused = _reused_entries(state.renamed, finished, existing)
    document = renamed_references(document, reused, COMPONENTS_POINTER)
    definitions = {
        name: renamed_references(body, reused, COMPONENTS_POINTER)
        for name, body in finished.items()
        if name not in reused
    }

    definitions = reachable_definitions(
        document, definitions, COMPONENTS_POINTER, existing
    )
    _write_components(components, definitions)
    return document


def _reuse_candidates(natural: str, existing: dict[str, Any]) -> list[str]:
    """Return the entries a definition with this name could be, best first.

    The name it would have had, then the ones an earlier call gave a
    definition that had to step aside the same way (``Pet_2``, ``Pet_3``, or
    for a generated name every other generated one), in numeric order. That
    order makes the choice the same on every call.
    """
    # A kept name steps aside to ``<name>_2``. A generated one takes the next
    # free ``schemaN``, but a kept name can look generated (a decoded
    # ``schema1``), so a name of that shape looks in both families.
    suffixed = re.compile(rf"{re.escape(natural)}_([0-9]+)")
    generated = _GENERATED_NAME.fullmatch(natural) is not None
    family = [
        name
        for name in existing
        if suffixed.fullmatch(name) or (generated and _GENERATED_NAME.fullmatch(name))
    ]

    others = sorted(
        (name for name in family if name != natural),
        key=lambda name: (
            int(name.rsplit("_", 1)[-1].removeprefix("schema")),
            name,
        ),
    )
    return [natural, *others] if natural in existing else others


def _reused_entries(
    renamed: dict[str, str],
    definitions: dict[str, Any],
    existing: dict[str, Any],
) -> dict[str, str]:
    """Pick, for each definition that stepped aside, the entry it is the same as.

    ``renamed`` maps each definition that had to take another name to the name
    it would have had. Sameness holds or fails for a whole group at once: two
    definitions referring to each other are only the same as two entries
    referring to each other. So every pairing the names allow starts out as
    possible, and one that does not hold, given the others, is dropped, until
    none is. What is left agrees with itself, and each definition takes the
    best entry left for it. On the same input that is always the same entry.
    """
    candidates = {
        name: _reuse_candidates(natural, existing)
        for name, natural in renamed.items()
        if name in definitions
    }
    pairs = {(name, entry) for name, options in candidates.items() for entry in options}
    while failing := {
        (name, entry)
        for name, entry in pairs
        if not same_up_to_references(
            definitions[name], existing[entry], COMPONENTS_POINTER, pairs, candidates
        )
    }:
        pairs -= failing

    reused: dict[str, str] = {}
    for name, options in candidates.items():
        pick = next((entry for entry in options if (name, entry) in pairs), None)
        if pick is not None:
            reused[name] = pick

    return reused


def _write_components(components: dict[str, Any], definitions: dict[str, Any]) -> None:
    """Add the finished definitions to the caller's Components Object.

    The names were chosen around the entries the caller had when the call
    began. A custom serializer could have added one since (by calling
    ``to_openapi`` with the same components, say), and replacing that would
    break whatever refers to it, so a clash is refused instead.
    """
    if not definitions:
        return

    schemas = component_schemas(components) or {}
    clashing = sorted(
        name
        for name, body in definitions.items()
        if name in schemas and not _json_equal(schemas[name], body)
    )
    if clashing:
        message = (
            f"to_openapi cannot add {', '.join(clashing)} to components: an "
            "entry by that name was added while the schema was rendered"
        )
        raise SchemaError(message)

    components.setdefault("schemas", schemas).update(definitions)


def _finished(node: Any, version: str) -> Any:
    """Run the passes over a rendered schema that need all of it to be there."""
    finished = _admit_null(node, version)
    if version == _V3_0:
        finished = _as_3_0(finished)
    return finished


def _admit_null(node: Any, version: str) -> Any:
    """Make every nullable schema actually accept null, per the OpenAPI version.

    A ``nullable: true`` schema that also carries an ``enum`` rejects null unless
    null is in the enum (the flag admits the null *type*, not a value outside the
    enumerated set), so null is added to such an enum. On 3.1 there is no
    ``nullable`` keyword at all, so it is rewritten as ``"null"`` on the type.

    Admitting null can widen a branch (see ``_oa_null``), and a ``oneOf`` chosen
    while rendering did not know that yet. One with a branch that widened here is
    relaxed to ``anyOf``, the way ``_oa_some_of`` does it for a widening it saw.
    Only its own branches count: a widening elsewhere in the schema, in a
    property say, leaves a ``oneOf`` beside it exact.
    """
    if not isinstance(node, dict):
        return node

    result: dict[str, Any] = {}
    relax = False
    for key, value in node.items():
        before = widenings()
        if key in _SUBSCHEMA_KEYWORDS:
            result[key] = _admit_null(value, version)
        elif key in _SUBSCHEMA_LIST_KEYWORDS and isinstance(value, list):
            result[key] = [_admit_null(branch, version) for branch in value]
            if key == "oneOf":
                relax = widenings() != before
        elif key in _NAME_MAPS and isinstance(value, dict):
            result[key] = {
                name: _admit_null(child, version) for name, child in value.items()
            }
        else:
            # Data, not a schema: ``{"nullable": true}`` in a ``const``, an ``x-``
            # extension or a ``discriminator`` is a value someone wrote, and
            # rewriting it would change what it says.
            result[key] = value

    if relax:
        result = _one_of_as_any_of(result)
    if result.get("nullable") is True:
        _mark_nullable(result, version)
    return result


def _as_3_0(node: Any) -> Any:
    """Apply the 3.0 fix-ups to every schema in a finished document, in one walk.

    Each fix-up only looks at the schema it is given, after its subschemas are
    done, so both run on the same walk: a document is walked once, not once per
    fix-up. Only the keywords that hold subschemas are followed: anything else
    (an ``x-`` extension, a ``discriminator`` mapping, an ``enum``, a
    ``default``) is data that merely may look like a schema, and stays as
    written.
    """
    if not isinstance(node, dict):
        return node

    result = dict(node)
    for key in _SUBSCHEMA_KEYWORDS:
        if key in result:
            result[key] = _as_3_0(result[key])
    for key in _SUBSCHEMA_LIST_KEYWORDS:
        if isinstance(result.get(key), list):
            result[key] = [_as_3_0(branch) for branch in result[key]]
    for key in _NAME_MAPS:
        if isinstance(result.get(key), dict):
            result[key] = {name: _as_3_0(child) for name, child in result[key].items()}

    _give_array_items(result)
    return _with_lone_reference(result)


def _give_array_items(result: dict[str, Any]) -> None:
    """Give an array schema in a 3.0 document an ``items``, as 3.0 requires.

    OpenAPI 3.0 says ``items`` must be present when ``type`` is ``array``. Many
    renderings type an array without saying what its items are: an empty list
    (``maxItems: 0``), a ``Length`` branch, a ``Unique``, a 3.0 ``ExactSequence``
    or ``Contains`` that dropped its keyword. Each gets ``items: {}``, any item,
    which is what it already meant.

    It runs on the finished document (see ``_as_3_0``). Added while an ``All``
    still merges, an empty ``items`` would conflict with a sibling's typed one.
    """
    if result.get("type") == "array" and "items" not in result:
        result["items"] = {}


def _with_lone_reference(result: dict[str, Any]) -> dict[str, Any]:
    """Move what sits beside a ``$ref`` in a 3.0 schema where it still counts.

    OpenAPI 3.0 ignores every keyword next to a ``$ref``. A merge can still put
    one there (an ``All`` of a reference and a bound, say), and a 3.0 reader
    would then let through what the bound turns away. In an ``allOf`` beside
    the reference it holds again.

    What describes the schema is ignored there just as well, and some of it
    is no description at all: ``writeOnly`` from a ``Secret`` tells a client
    never to show the value. So any keyword beside a reference makes it an
    ``allOf`` of its own, and the description sits next to that, where 3.0
    reads it. Choosing which annotations matter would only be a list to get
    wrong. A bare reference stays as it is.
    """
    if "$ref" not in result or len(result) == 1:
        return result

    # An extension is about the schema as written, so it stays outside too.
    described = {
        key: value
        for key, value in result.items()
        if key in _ANNOTATIONS or (isinstance(key, str) and key.startswith("x-"))
    }
    asserted = {
        key: value
        for key, value in result.items()
        if key != "$ref" and key not in described
    }
    branches = (
        [{"$ref": result["$ref"]}, asserted] if asserted else [{"$ref": result["$ref"]}]
    )
    return {"allOf": branches, **described}


# The keywords whose value is one subschema, and those whose value is a list of
# them, from the JSON Schema 2020-12 vocabulary that OpenAPI 3.1 takes in whole
# (and ``additionalItems`` from before it). With ``_NAME_MAPS`` these are every
# place a schema nests in another, including the ones only a custom serializer
# answer would use.
_SUBSCHEMA_KEYWORDS = (
    "items",
    "additionalItems",
    "additionalProperties",
    "not",
    "contains",
    "propertyNames",
    "if",
    "then",
    "else",
    "unevaluatedItems",
    "unevaluatedProperties",
    "contentSchema",
)
_SUBSCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")


_COMBINATORS = ("anyOf", "oneOf", "allOf")

# Keywords whose value maps names to schemas (so a property named ``enum`` still
# holds a schema). Any keyword outside these and the subschema keywords holds
# data, which the passes over a finished document leave as written.
_NAME_MAPS = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"},
)


def _one_of_as_any_of(result: dict[str, Any]) -> dict[str, Any]:
    """Relax a ``oneOf`` to ``anyOf``, keeping the place of the keyword.

    Beside an ``anyOf`` the schema already has, the relaxed one cannot share the
    key, so the two stand as separate entries of an ``allOf``. What describes the
    schema as a whole, its ``nullable`` flag above all, stays on the outside,
    where the rest of the pass still reads it.
    """
    if "anyOf" not in result:
        return {
            ("anyOf" if key == "oneOf" else key): value for key, value in result.items()
        }

    described = {key: value for key, value in result.items() if key in _ANNOTATIONS}
    asserted = {
        key: value
        for key, value in result.items()
        if key != "oneOf" and key not in _ANNOTATIONS
    }
    return {"allOf": [asserted, {"anyOf": result["oneOf"]}], **described}


# Keywords that describe a schema without deciding what it accepts.
_ANNOTATIONS = frozenset(
    {"nullable", "description", "title", "default", "readOnly", "writeOnly"}
)


def _takes_a_null_branch(result: dict[str, Any]) -> bool:
    """Whether a null branch can simply join the schema's ``anyOf``.

    Only when the schema is nothing but that ``anyOf``: a branch added there is
    an alternative for the whole schema. Beside anything else that asserts (a
    ``type``, an ``enum``, a second combinator, a ``not``) the new branch would be
    an alternative within that one keyword, and the others would go on refusing
    null. In an ``allOf`` it would be one more thing every value has to satisfy,
    and in a ``oneOf`` a second match for a null another branch takes already.
    """
    return "anyOf" in result and result.keys() <= _ANNOTATIONS | {"anyOf"}


def _mark_nullable(result: dict[str, Any], version: str) -> None:
    """Rewrite a ``nullable: true`` dict so it actually accepts null on ``version``.

    A ``nullable`` flag is inert on an ``enum`` (null must be a member) and on a
    combinator (3.0 ignores it there), so null is added as an enum member or a
    dedicated branch. On 3.1 there is no ``nullable`` keyword, so it becomes
    ``"null"`` on the type.
    """
    enum = result.get("enum")
    if isinstance(enum, list) and None not in enum:
        result["enum"] = [*enum, None]

    if _takes_a_null_branch(result):
        # A combinator has no type to carry null, so admit it with a branch.
        result["anyOf"] = [*result["anyOf"], _oa_null(version)]
        result.pop("nullable", None)
        return

    described = {
        key: value
        for key, value in result.items()
        if key in _ANNOTATIONS and key != "nullable"
    }
    asserted = {key: value for key, value in result.items() if key not in _ANNOTATIONS}
    if version != _V3_1 and asserted == _NOTHING:
        # Nothing or null is null alone, like ``Maybe(In([]))``. A branch of the
        # null 3.0 spells as a nullable object would let every object through,
        # where an enum of null alone is exact. (3.1 spells nothing ``false``.)
        result.clear()
        result.update({"enum": [None], "nullable": True})
        result.update(described)
        return

    if "not" in result or "$ref" in result or any(k in result for k in _COMBINATORS):
        # A negation has no type to carry null either, and 3.0 ignores the flag
        # beside one, so ``Maybe(NotIn([None]))`` came out rejecting the null it
        # exists to accept. A combinator that cannot simply take a null branch is
        # in the same position, and so is a reference, beside which 3.0 ignores
        # every keyword. Everything the schema asserted moves into one
        # branch of a union with null, which keeps the siblings honest: "all of
        # this, or null" rather than "all of this, and separately maybe null".
        #
        # What describes the schema (its description, its default, ``writeOnly``)
        # stays on the outside, where a reader of the property looks for it.
        result.clear()
        result["anyOf"] = [asserted, _oa_null(version)]
        result.update(described)
        return

    if version == _V3_1:
        del result["nullable"]
        node_type = result.get("type")
        # The renderer only ever carries ``nullable`` beside a scalar ``type``; a
        # type array is produced here, so there is no list case to widen.
        if isinstance(node_type, str):
            result["type"] = [node_type, "null"]


def _oa(
    node: Any,
    custom: Any,
    version: str,
    *,
    required_default: bool = False,
    extra: ExtraPolicy = PREVENT_EXTRA,
) -> dict[str, Any]:
    """Convert one schema node into an OpenAPI Schema object.

    ``required_default`` is the schema-wide ``required=`` policy for the mapping
    being rendered: a bare key under ``Schema(..., required=True)`` demands
    presence. It is read off each ``Schema`` as it is unwrapped (a nested one with
    its own setting overrides the outer), carried into mapping values and sequence
    items, and, matching ``to_json_schema``, not into leaf validators.

    ``extra`` is the extra-key policy for that mapping, read off each ``Schema``
    the same way. It travels further than ``required_default``: the engine hands
    it on through mapping values, sequence items, combinator branches and
    ``Maybe``, so a bare dict in any of those is as open as the mapping around it.
    """
    # A ``Schema`` value is itself a valid validator, so schemas can nest. Unwrap
    # every layer: the innermost one does the validation, so its policy wins. A
    # subclass with its own ``__call__`` is not unwrapped: the override decides
    # what it accepts, and the gate below widens it once the custom hook has had
    # its say. Nor is one the custom hook claims, or that describes itself.
    if (
        isinstance(node, Schema)
        and overridden_base(node) is None
        and not has_its_own_say(node)
    ):
        return hoisted_scope(
            partial(
                _oa,
                node.schema,
                custom,
                version,
                required_default=node.required,
                extra=node.extra,
            ),
            node,
        )

    if custom is not None:
        claimed = custom_field(node, custom)
        if claimed is not None:
            return claimed

    # The author's description of the node comes before anything read off the
    # node itself, and renders as if it were written here.
    description = description_of(node)
    if description is not None:
        with describing(node):
            return _oa(
                description,
                custom,
                version,
                required_default=required_default,
                extra=extra,
            )

    base = overridden_base(node)
    if base is not None:
        return _open(overridden_call(node, base))

    if node is Self:
        return _oa_self()

    if isinstance(node, _DeferredRef):
        return _oa_reference(node, custom, version)

    if isinstance(node, dict):
        # The strict default (``PREVENT_EXTRA``) closes the object; ``ALLOW_EXTRA``
        # and ``REMOVE_EXTRA`` both accept extra keys, so they stay open. A
        # callable policy may keep any key, so it renders as ``ALLOW_EXTRA`` does,
        # which is wider than the schema whenever a name can reach the callable.
        keeps_unknown = callable(extra) or extra == ALLOW_EXTRA
        if callable(extra) and policy_sees_a_name(node):
            _imprecise("a per-key extra= callable")
        return _oa_mapping(
            node,
            custom,
            version,
            True if keeps_unknown else None,
            closed=not keeps_unknown and extra != REMOVE_EXTRA,
            required_default=required_default,
            extra=extra,
        )
    if isinstance(node, list | tuple | set | frozenset):
        return _oa_sequence(
            node, custom, version, required_default=required_default, extra=extra
        )

    generic = _oa_generic(node, custom, version)
    if generic is not None:
        return generic

    return _oa_leaf(node, custom, version, extra=extra)


def _oa_self() -> dict[str, Any]:
    """Render a ``Self``, the recursive reference to the schema it is bound to.

    Without components that is ``#``, the document root, the common top-level
    recursive-schema case. A ``Self`` inside a nested ``Schema`` refers to that
    schema instead, which a reference to the root would get wrong in both
    directions, and with no place to hoist it to it renders open. With
    components every scope a ``Self`` refers to goes there, the root included.
    """
    if can_hoist():
        return render_self()

    if self_is_document_root():
        return {"$ref": "#"}

    return _open("a Self inside a nested Schema, which is not the document root")


def _oa_reference(node: _DeferredRef, custom: Any, version: str) -> dict[str, Any]:
    """Render a ``$ref`` the decoder read in, as a reference into the components.

    Its target is rendered once, under the name it was decoded with where it
    had one. Without components there is nowhere to put it, and inlining it
    instead could double the document with every reference, or never end.
    """
    if not can_hoist():
        return _open(
            f"the $ref {node.pointer!r} without components= to hold its target"
        )

    return hoisted_reference(
        node, node.pointer, partial(_oa, node.schema, custom, version)
    )


def _oa_generic(node: Any, custom: Any, version: str) -> dict[str, Any] | None:
    """Render a parameterized ``list``/``set``/``tuple``/``dict``, or None.

    Mirrors voluptuous-openapi: the schema calls the alias and never checks the
    items, so the document names the type the author declared. A parameterized
    sequence is an array of its item type; a tuple of mixed types declares no
    single item type and is a plain array (voluptuous-openapi renders the first
    type, which rejects the declared rest). A ``dict[K, V]`` becomes an object
    whose ``additionalProperties`` come from the ``{K: V}`` mapping, with ``V``
    being ``Any`` or a ``TypeVar`` meaning an open object. Anything else (a bare
    type, ``frozenset[int]``) returns None.
    """
    origin = get_origin(node)
    args = get_args(node)

    if origin in (list, set, tuple) and args:
        item_type = single_item_type(args)
        if item_type is MIXED_ITEMS:
            return _oa_type(list, version)
        return _oa_sequence([item_type], custom, version)
    if origin is dict and len(args) == 2:
        key_type, value_type = args
        if value_type is Any or isinstance(value_type, TypeVar):
            return _oa_type(dict, version)
        return _oa_mapping({key_type: value_type}, custom, version, None)
    return None


_NO_DEFAULT = object()


def _declines(resolved: Any) -> bool:
    """Whether a resolved default declined to supply a value.

    The engine reads any ``Undefined`` instance as a decline, not only the
    ``UNDEFINED`` singleton, so this tests the type rather than identity.
    """
    return resolved is not _NO_DEFAULT and isinstance(resolved, Undefined)


def _resolve_default(marker: Any) -> Any:
    """Call a marker's default factory once, or report that it carries none.

    The factory is user code and may be one-shot or stateful, so a conversion asks
    it once per key and every decision reads that one result.
    """
    factory = getattr(marker, "default", None)
    if factory is None or isinstance(factory, Undefined):
        return _NO_DEFAULT
    return factory()


def _record_variable_key(
    pkey: Any,
    pval: dict[str, Any],
    variable_keys: list[Any],
    variable_values: list[dict[str, Any]],
    *,
    demands: bool,
) -> None:
    """Record a key that matches by shape, reporting a presence rule it cannot carry.

    A shape key has no name to put in ``required``. If the mapping demands one
    anyway (a bare type key under ``required=True``, or ``Required(str)``), no
    keyword says "some property matching this must exist", so the document accepts
    its absence: a widening, which strict mode refuses.
    """
    if demands:
        _open("a required key matched by shape rather than by name")
    variable_keys.append(pkey)
    variable_values.append(pval)


def _oa_property_names(
    key_names: list[Any],
    constraining_keys: list[MappingKey],
    custom: Any,
    version: str,
    *,
    every_name_reaches_them: bool,
) -> dict[str, Any] | None:
    """Return the ``propertyNames`` the variable keys add up to, or None.

    The rule is ``to_json_schema``'s, since OpenAPI 3.1 is JSON Schema. OpenAPI
    3.0 has no ``propertyNames`` keyword, so a key constraint the rule would emit
    is dropped there instead, and the drop reported: the document accepts names
    the mapping rejects.
    """
    property_names = property_names_for(
        key_names,
        constraining_keys,
        render=lambda key: _oa(key, custom, version),
        every_name_reaches_them=every_name_reaches_them,
        widen=_open,
    )
    if property_names is None or version == _V3_1:
        return property_names

    _open("a key validator on OpenAPI 3.0, which has no propertyNames keyword")
    return None


def _oa_mapping(  # noqa: PLR0913, PLR0915 - the mapping and each of its policies
    node: dict[Any, Any],
    custom: Any,
    version: str,
    additional: Any,
    *,
    closed: bool = True,
    required_default: bool = False,
    extra: ExtraPolicy = PREVENT_EXTRA,
) -> dict[str, Any]:
    """Render a mapping as an OpenAPI object, mirroring convert()'s key rules.

    ``closed`` and ``additional`` say how this object treats an undeclared key;
    ``extra`` is the policy they came from, handed on to the values.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []
    # The variable keys and their value schemas, gathered so universality is
    # decided across the whole mapping rather than one entry at a time: a partial
    # key must not undo what a universal one established.
    variable_keys: list[Any] = []
    variable_values: list[dict[str, Any]] = []
    # ...and the keys that do not cover every name, which become
    # ``propertyNames``. Kept raw and rendered only once it is known they are
    # needed (see ``property_names_for``).
    constraining_keys: list[MappingKey] = []
    # The variable keys that keep what they match. A ``Remove`` is left out: it
    # never rejects, it passes the key on, so it does not stand between a property
    # and the extra-key policy.
    keeping_keys: list[Any] = []
    # The variable ``Remove`` keys that may match a name, and their value
    # schemas: what a name can still hold when a ``Forbidden`` key rejects
    # everything after them.
    removing_keys: list[Any] = []
    removing_values: list[dict[str, Any]] = []
    # The properties a ``Remove`` key wrote, which are finished once the object's
    # ``additionalProperties`` is known.
    removed: dict[str, dict[str, Any]] = {}
    constraint_groups: list[list[str]] = []
    inclusive: dict[str, list[list[str]]] = {}
    exclusive: dict[str, ExclusiveGroup] = {}

    # Every key read once, marker chain and all, with the facts that depend on all
    # of them: precedence does not follow declaration order, so a name two keys
    # can match, the names an ``Alias`` claims and the groups that cannot be
    # rendered are known before the first key is.
    keys = classify_mapping(node, required_default=required_default)
    for entry in keys.entries:
        marker = entry.marker
        pkey = entry.name
        if isinstance(marker, Forbidden):
            # Checked before the value is rendered: the engine never validates it,
            # so it says nothing about what the object accepts, and a value with
            # no OpenAPI form must not make strict mode refuse. One that matches by
            # shape names no property; ``forbids_every_other_name`` weighs it once
            # every key is known, since what it rejects depends on the others.
            forbid_listed_names(
                entry,
                properties,
                keys,
                nothing=partial(_oa_nothing, version),
                widen=_open,
            )
            continue

        pval = _oa(
            entry.value,
            custom,
            version,
            required_default=required_default,
            extra=extra,
        )
        # The wildcard shortcut below is about what the value rendered as: an
        # ``object`` a custom serializer answered for constrains what it says.
        wildcard = not pval and encoded_as(entry.value) is object
        if entry.description:
            pval["description"] = entry.description
        # User code, possibly one-shot or stateful: ask it once, read it twice.
        resolved_default = _resolve_default(marker)
        if (
            isinstance(marker, Required | Optional | Alias)
            and resolved_default is not _NO_DEFAULT
        ):
            # A non-JSON default (a ``datetime``, say) is rendered JSON-safe, or
            # omitted when it has no representation, so the emitted document never
            # crashes ``json.dumps``.
            default = json_safe(resolved_default)
            if default is not UNREPRESENTABLE:
                pval["default"] = default
        if entry.secret:
            pval["writeOnly"] = True
        if isinstance(marker, Required) and _declines(resolved_default):
            # A required key may go unfilled and then be reported missing, which
            # no keyword here can express; the document accepts its absence. An
            # optional key's absence never fails, so a decline there loses nothing.
            _open("a default that may decline to fill a required key")
        # Only a concrete string key can be named in ``required``. A key that
        # matches by shape (a type, a callable) has no name to demand.
        if entry.demands and entry.kind is KeyKind.NAME:
            required.append(pkey)

        _record_group_member(
            entry,
            _GroupState(keys.contested, keys.abandoned_groups, inclusive, exclusive),
        )

        if isinstance(marker, Alias):
            _declare_alias(marker, entry.claimed, pval, properties, constraint_groups)
        elif entry.kind is KeyKind.NAMES:
            props, any_group = _expand_any_key(
                entry.names,
                pval,
                required=entry.demands,
                wildcard=wildcard,
            )
            # A name an alias claims is dropped before this key could match it,
            # so it stays the open property the alias declares.
            # A name that already has a property keeps it. A literal key is found
            # before this key is tried, wherever it is declared, and one declared
            # later overwrites what is written here.
            written = {
                name: (
                    _open("a property for a name another key is tried for first")
                    if name in keys.handed_elsewhere
                    else prop
                )
                for name, prop in props.items()
                if name not in keys.claimed_names and name not in properties
            }
            properties.update(written)
            if isinstance(marker, Remove):
                removed.update(written)
            # The properties stand either way; only the at-least-one rule needs
            # this key to own every name it lists.
            if any_group is not None:
                if keys.contested.isdisjoint(any_group):
                    constraint_groups.append(any_group)
                else:
                    _open("a presence rule for a name another key can also match")
        elif entry.kind is KeyKind.NAME:
            properties[pkey] = pval
            if isinstance(marker, Remove):
                # A dict of its own, so the property can be told from one a later
                # key writes, whatever a custom serializer hands back.
                properties[pkey] = removed[pkey] = pval.copy()
        elif entry.kind is KeyKind.NAMELESS:
            # A non-string literal key (``1``, ``None``) never matches a property
            # name, which is always a string, so it adds nothing to the document.
            # Treating it as a shape key would hand its value schema to every
            # undeclared name. A required one rejects every object, though, and
            # the document cannot say that.
            if entry.demands:
                _open("a required key no property name can be")
        else:
            _record_variable_key(
                pkey, pval, variable_keys, variable_values, demands=entry.demands
            )
            if not covers_every_property_name(pkey):
                # A universal key is no constraint. It constrains nothing, and
                # ``Extra`` has no leaf form, so rendering it would report a
                # widening that is not happening.
                constraining_keys.append(entry)
            if isinstance(marker, Remove):
                if may_match_a_name(pkey):
                    removing_keys.append(pkey)
                    removing_values.append(pval)
            else:
                keeping_keys.append(pkey)

    if forbids_every_other_name(keys, closed=closed, widen=_open):
        # Only the ``Remove`` keys tried before it still let a name through; every
        # other variable key is never reached. No key schema is left for
        # ``propertyNames``: a ``Remove`` that matches every name has none, and one
        # that does not was just reported as a widening.
        variable_keys = removing_keys
        variable_values = removing_values
        keeping_keys = []
        constraining_keys = []
        additional = either(removing_values) if removing_values else dict(_NOTHING)
    else:
        additional = _absorb_extra(
            variable_values, keeping_keys, additional, closed=closed
        )
    let_removed_properties_pass_on(
        keys,
        properties,
        removed,
        _undeclared_values(variable_values, keeping_keys, additional, closed=closed),
        exact=passing_on_is_exact(variable_keys, keeping_keys, open_policy=not closed),
        widen=_open,
    )

    # A declared property is matched ahead of the variable keys and never sees
    # them, and an open mapping lets an unmatched key through with any value.
    property_names = _oa_property_names(
        variable_keys,
        constraining_keys,
        custom,
        version,
        every_name_reaches_them=closed and not properties,
    )

    dependent_required, group_constraints = _group_constraints(
        inclusive, exclusive, version
    )
    constraints = _ObjectConstraints(
        property_names=property_names,
        required_any=constraint_groups,
        dependent_required=dependent_required,
        all_of=group_constraints,
    )
    return _assemble_object(
        properties, required, additional, constraints, closed=closed
    )


def _declare_alias(
    marker: Alias,
    claimed: str | None,
    value: dict[str, Any],
    properties: dict[str, Any],
    constraint_groups: list[list[str]],
) -> None:
    """Add the properties and the presence rule an ``Alias`` key stands for.

    Each accepted name renders as a property carrying the value schema. A
    canonical name the alias does not accept (``claimed``) is still claimed by it,
    so the object has to let it through with any value. A required alias with no default demands
    at least one of its names, an object-level constraint like a required ``Any``
    key; a default fills the empty case, so with one it demands no name.
    """
    names = [str(alias_name) for alias_name in marker.input_names]
    for name in names:
        properties[name] = value.copy()

    if claimed is not None:
        properties[claimed] = {}

    if marker.required and isinstance(marker.default, Undefined):
        constraint_groups.append(names)


def _oa_nothing(version: str) -> Any:
    """Render the schema no value satisfies, in the version's own spelling.

    OpenAPI 3.1 is JSON Schema, where ``false`` says it. OpenAPI 3.0 has no
    boolean schemas, so there it is the negation of the empty schema.
    """
    if version == _V3_1:
        return False
    return dict(_NOTHING)


@dataclass
class _ObjectConstraints:
    """The object-level constraints collected while walking a mapping's keys.

    ``property_names`` is the 3.1 key schema every property name must match.
    ``required_any`` is the list of at-least-one name groups (a required ``Any``
    key), combined into one ``anyOf``. ``dependent_required`` is the merged 3.1
    all-or-none map. ``all_of`` holds the remaining group constraints (3.0
    all-or-none and every ``Exclusive`` group).
    """

    property_names: dict[str, Any] | None = None
    required_any: list[list[str]] = field(default_factory=list)
    dependent_required: dict[str, list[str]] = field(default_factory=dict)
    all_of: list[dict[str, Any]] = field(default_factory=list)


def _group_constraints(
    inclusive: dict[str, list[list[str]]],
    exclusive: dict[str, ExclusiveGroup],
    version: str,
) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    """Build the constraints for the Inclusive and Exclusive groups.

    Returns a ``(dependentRequired, allOf)`` pair. An ``Inclusive`` group is
    all-or-none: on OpenAPI 3.1 (JSON Schema 2020-12) it merges into one
    ``dependentRequired`` sibling, the idiomatic keyword ``from_openapi`` reads
    back into an ``Inclusive`` group. OpenAPI 3.0 lacks ``dependentRequired`` (and
    silently ignores it), so there each group renders under ``allOf`` instead. An
    ``Exclusive`` group (at most one, or exactly one when required with no default)
    always renders under ``allOf``. The ``allOf`` entries never collide on a
    keyword with each other or with the ``dependentRequired`` sibling.
    """
    dependent: dict[str, list[str]] = {}
    all_of: list[dict[str, Any]] = []
    if version == _V3_1:
        # A group holding a member that covers several names cannot be said with
        # ``dependentRequired``, so it comes back as ``allOf`` entries instead.
        dependent, inclusive_all_of = inclusive_constraints(inclusive.values())
        all_of += inclusive_all_of
    else:
        all_of += [
            _oa_inclusive_30(members)
            for members in inclusive.values()
            if len(members) > 1
        ]
    all_of += [
        constraint
        for constraint in (exclusive_constraint(group) for group in exclusive.values())
        if constraint
    ]
    return dependent, all_of


@dataclass
class _GroupState:
    """The group accumulators for one mapping, and what may not be rendered."""

    contested: frozenset[str]
    abandoned: frozenset[str]
    inclusive: dict[str, list[list[str]]]
    exclusive: dict[str, ExclusiveGroup]


def _record_group_member(entry: MappingKey, state: _GroupState) -> None:
    """Record a group marker's member, when its names can carry a constraint.

    The member is the names that satisfy it: one for a literal key, all of them for
    an ``Any`` over literals (still one member, any of its names satisfying it). A
    variable key names nothing renderable, and a name another key can also match
    belongs to whichever the engine tries first, so neither takes a constraint.
    """
    marker = entry.marker
    if not isinstance(marker, Inclusive | Exclusive):
        return

    names = entry.names
    if not names:
        # A variable key matches by shape, so its group was never expressible.
        return
    if not state.contested.isdisjoint(names):
        # Dropping the rule widens the document, which is what strict mode exists
        # to refuse; otherwise it is the best-effort default.
        _open("a group rule for a name another key can also match")
        return

    if isinstance(marker, Inclusive):
        if marker.group_of_inclusion in state.abandoned:
            return
        state.inclusive.setdefault(marker.group_of_inclusion, []).append(names)
    else:
        if marker.group_of_exclusion in state.abandoned:
            return
        group = state.exclusive.setdefault(marker.group_of_exclusion, ExclusiveGroup())
        group.members.append(names)
        group.required = group.required or marker.group_required
        group.has_default = group.has_default or not isinstance(
            marker.default, Undefined
        )


def _oa_inclusive_30(members: list[list[str]]) -> dict[str, Any]:
    """Render an all-or-none group for OpenAPI 3.0, which lacks ``dependentRequired``.

    All-or-none is spelled with the keywords 3.0 does have: exactly one of "every
    member present" or "no member present" holds, which rejects any partial
    combination. A group of literal keys keeps the compact ``required`` list it has
    always emitted; only a member covering several names needs the ``allOf`` form.
    """
    every = (
        {"required": [member[0] for member in members]}
        if all(len(member) == 1 for member in members)
        else {"allOf": [member_present(member) for member in members]}
    )
    return {
        "oneOf": [
            every,
            {"not": {"anyOf": [member_present(member) for member in members]}},
        ],
    }


def _expand_any_key(
    names: list[str],
    pval: dict[str, Any],
    *,
    required: bool,
    wildcard: bool,
) -> tuple[dict[str, Any], list[str] | None]:
    """Expand an ``Any`` key's names into (properties to add, constraint group)."""
    if required:
        # A wildcard value constrains nothing, so each name gets an open schema
        # rather than the rendered ``object``. It cannot be left out: the mapping
        # is closed by default, and an ``anyOf`` demanding a name that
        # ``additionalProperties: false`` then forbids is a document nothing
        # satisfies, while the engine accepts ``{"a": 1}``.
        props = (
            {name: {} for name in names}
            if wildcard
            else {name: pval.copy() for name in names}
        )
        return props, names
    return {name: pval.copy() for name in names}, None


def _absorb_extra(
    variable_values: list[dict[str, Any]],
    keeping_keys: list[Any],
    additional: Any,
    *,
    closed: bool,
) -> Any:
    """Fold the variable-key value schemas into the object's ``additionalProperties``.

    An open mapping keeps them as long as *some* key covers every property name,
    because then no name reaches the extra policy and the value schemas describe
    every property there is. ``Extra`` is universal by definition (it catches
    every unmatched key), as are ``str`` (every JSON property name is one) and
    ``object``.

    Only when every variable key is partial does the object render open.
    ``{int: int}`` with ``REMOVE_EXTRA`` accepts ``{"a": None}``, since "a" matches
    no schema key and the policy lets it through with any value, so
    ``additionalProperties: {"type": "integer"}`` would reject what the mapping
    accepts. That drop is a widening, and so an error under ``strict``.

    A ``Remove`` is not among ``keeping_keys``. It passes on a value it does not
    match, so ``{Remove(str): int}`` with ``ALLOW_EXTRA`` accepts any value under
    any name, however universal its key is, and rendering that open loses nothing.

    Universality is judged by identity. ``key in (str, object)`` would ask an
    arbitrary key validator whether it equals ``str``, and a validator's ``__eq__``
    is user code that can answer anything.
    """
    if not variable_values:
        return additional

    if not (closed or any(map(covers_every_property_name, keeping_keys))):
        if keeping_keys:
            _open("a partial variable key on an open mapping")
        return True

    # The merge below forgets which value goes with which key; say so where that
    # lets a value through under a name whose key would refuse it.
    report_unpaired_values(variable_values, widen=_open)

    # An "any value" value (``object``, an un-hinted callable) folds to the open
    # ``additionalProperties``: ``{}`` and ``true`` say the same thing, and ``true``
    # is what voluptuous-openapi emits for ``{str: object}``. An "any object" value
    # (a bare ``dict``) folds the same way, matching voluptuous-openapi.
    if any(not pval or pval == _OPEN_OBJECT for pval in variable_values):
        return True

    if len(variable_values) == 1:
        return variable_values[0]

    # Several variable keys, so a property matching any one of them is valid.
    # Taking the first would reject what the others accept: ``{int: int, str: str}``
    # takes ``{"key": "value"}`` through its ``str`` key, and every JSON property
    # name is a string, so an integer-only rendering rejects most of what the
    # mapping allows. The union is the only rendering that does not narrow.
    return {"anyOf": variable_values}


def _undeclared_values(
    variable_values: list[dict[str, Any]],
    keeping_keys: list[Any],
    additional: Any,
    *,
    closed: bool,
) -> Any:
    """Return what a name the object does not declare may hold.

    A ``Remove`` passes a key on to exactly that, so this is what its property
    borrows.

    That is ``additional`` once the extra-key policy is filled in: with no
    variable key to say so, a closed mapping takes nothing and an open one
    anything.

    One case differs. ``_absorb_extra`` folds an "any object" value to an open
    ``additionalProperties``, which is how voluptuous-openapi renders it. A
    property that borrowed that would take a string where the mapping wants an
    object, so here the value schemas are kept as they were rendered.
    """
    reaches_the_policy = not (
        closed or any(map(covers_every_property_name, keeping_keys))
    )
    if additional is True and all(variable_values) and not reaches_the_policy:
        if len(variable_values) == 1:
            return variable_values[0]
        return {"anyOf": variable_values}

    return additional or not closed


def _assemble_object(
    properties: dict[str, Any],
    required: list[str],
    additional: Any,
    constraints: _ObjectConstraints,
    *,
    closed: bool,
) -> dict[str, Any]:
    """Build the final object dict from the collected pieces.

    A closed mapping (the strict ``PREVENT_EXTRA`` default) emits
    ``additionalProperties: false`` so undeclared keys are rejected. An open one
    (``ALLOW_EXTRA``/``REMOVE_EXTRA``, or a variable-key value schema) emits the
    open ``additionalProperties`` and, when it has no declared properties and no
    variable-key schema, stays the bare open-object shape.
    """
    result: dict[str, Any] = {"type": "object"}

    if additional == _NOTHING:
        # Every undeclared name meets a ``Forbidden`` key, so the object takes no
        # name it does not declare, whatever the extra-key policy says. Both
        # versions spell that ``false``.
        additional, closed = False, True

    if properties or not additional:
        result["properties"] = properties
        # OpenAPI 3.0 requires ``required`` to be non-empty, so an empty list is
        # omitted rather than emitted (``required: []`` is invalid there).
        if required:
            result["required"] = required
    if additional:
        # ``True`` (open) or a variable-key value schema.
        result["additionalProperties"] = additional
    elif closed:
        # A closed mapping rejects undeclared keys; an open (REMOVE_EXTRA) one is
        # left without the keyword, accepting extra keys the way it strips them.
        result["additionalProperties"] = False
    if constraints.property_names is not None:
        result["propertyNames"] = constraints.property_names
    if constraints.required_any:
        result["anyOf"] = [
            {"required": list(combination)}
            for combination in itertools.product(*constraints.required_any)
        ]
    if constraints.dependent_required:
        # OpenAPI 3.1 all-or-none: a sibling ``from_openapi`` reads back as Inclusive.
        result["dependentRequired"] = constraints.dependent_required
    if constraints.all_of:
        # The remaining group constraints go under ``allOf`` so they never collide
        # on a keyword with each other or with the ``anyOf`` above.
        result["allOf"] = constraints.all_of
    return result


def _oa_sequence(
    node: Any,
    custom: Any,
    version: str,
    *,
    required_default: bool = False,
    extra: ExtraPolicy = PREVENT_EXTRA,
) -> dict[str, Any]:
    """Render a sequence schema as an OpenAPI array.

    A single element schema is the item schema. Several elements ([int, str])
    mean "each item matches any of these", so they merge into an ``anyOf`` item
    schema, not a positional ``items`` array (which would wrongly constrain by
    position). An empty sequence accepts only the empty array.
    """
    items = [
        _oa(item, custom, version, required_default=required_default, extra=extra)
        for item in ordered_values(node)
    ]
    if len(items) == 1:
        return {"type": "array", "items": items[0]}
    if not items:
        return {"type": "array", "maxItems": 0}
    return {"type": "array", "items": {"anyOf": items}}


def _oa_leaf(
    node: Any, custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any]:
    """Render a leaf node: a validator, a literal, a type, or None."""
    decoded = _oa_decoded(node, custom, version)
    if decoded is not None:
        return decoded

    formatted = tagged_format(node)
    if formatted is not None:
        return formatted

    combinator = _oa_combinator(node, custom, version, extra=extra)
    if combinator is not None:
        return combinator

    if isinstance(node, Coerce):
        node = node.type
    if isinstance(node, str | int | float | bool):
        # An infinity or NaN is no JSON number: open, never emitted raw.
        if json_safe(node) is UNREPRESENTABLE:
            return _open("a literal with no JSON form")
        note_cross_type_narrowing([node])
        return _integer_stamp_noted(
            {"type": _OPENAPI_TYPES[type(node)], "enum": [node]}, version
        )
    if node is None:
        return _oa_null(version)

    typed = _oa_type(node, version)
    if typed is not None:
        return typed

    presence = key_presence_constraint(node, dependent_required=version == _V3_1)
    if presence is not None:
        return presence

    conditional = conditional_required_constraint(
        node, modern_keywords=version == _V3_1
    )
    if conditional is not None:
        return conditional

    if callable(node):
        return _oa_callable(node, custom, version)

    return _open(f"the value {node!r}")


def _oa_callable(node: Any, custom: Any, version: str) -> dict[str, Any]:
    """Render a bare callable by the type hint of its first parameter.

    Mirrors voluptuous-openapi: inspect a function or method directly, or a
    callable instance through ``__call__``. The first parameter's annotation
    becomes the schema; missing or unusable annotations become an open schema.
    """
    try:
        hints = get_type_hints(
            node if isroutine(node) or isinstance(node, type) else node.__call__
        )
        params = list(signature(node).parameters.keys())
    except (AttributeError, TypeError, NameError, ValueError):
        # ``get_type_hints`` reads a class's ``__mro__`` through its metaclass,
        # which may hide it.
        return _open(f"the callable {node!r} (its signature cannot be inspected)")

    hint = hints.get(params[0], Any) if params else Any
    if hint is Any or isinstance(hint, TypeVar):
        return _open(f"the callable {node!r} (its first parameter has no type hint)")

    if isinstance(hint, UnionType) or get_origin(hint) is Union:
        members = [arg for arg in get_args(hint) if not isinstance(arg, TypeVar)]
        if len(members) > 1:
            hint = AnyValidator(*members)
        elif len(members) == 1 and members[0] is not _NONE_TYPE:
            hint = members[0]
        else:
            return _open(f"the callable {node!r} (its only hint is None or a TypeVar)")

    return _oa(hint, custom, version)


def _oa_combinator(
    node: Any, custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any] | None:
    """Render the combinators and constraint validators, or None if not one.

    The engine rebinds a combinator and a ``Maybe`` under the enclosing ``extra``
    policy, so their branches render under it too. ``Msg`` and the collection
    validators compile their contents under their own policy and do not.
    """
    if isinstance(node, All):
        return _oa_all(node, custom, version, extra=extra)
    bare = bare_bounds(node, partial(_oa_range, version=version))
    if bare is not None:
        return standalone(bare)

    temporal = temporal_format(node)
    if temporal is not None:
        return temporal

    if isinstance(node, FromEpoch):
        # A Unix timestamp on the wire is a number (``FromEpoch`` takes an int or a
        # fractional-second float); the datetime is internal.
        return {"type": "number"}

    default = default_to_schema(node)
    if default is not None:
        return default

    if isinstance(node, Match):
        # The same ECMA-262 dialect as JSON Schema, and an unanchored search too,
        # so the start anchor ``Match`` implies has to be written out. ``Match``
        # rejects anything but a string, and ``pattern`` on its own constrains only
        # strings, so the type has to travel with it.
        source = ecma_pattern(node.pattern, anchor=True)
        if source is None:
            _imprecise(f"the pattern of {node!r}")
            return {"type": "string"}

        return {"type": "string", "pattern": source}

    if isinstance(node, Equal | Literal):
        target = node.target if isinstance(node, Equal) else node.lit
        note_cross_type_narrowing([target])
        return _integer_stamp_noted(_oa_enum([target]), version)
    if isinstance(node, In):
        return _oa_in(node, version)
    if isinstance(node, NotIn):
        return _oa_not_in(node)
    if is_one_of(node, _OPENAPI_FORMATS):
        # A ``format`` widens (see ``string_format``), and this one has no type.
        note_widening()
        return {"format": _OPENAPI_FORMATS[node]}

    if isinstance(node, Msg):
        # ``Msg`` only swaps the error message; the shape is the wrapped validator.
        return hoisted_scope(partial(_oa, node.validator, custom, version), node)
    if isinstance(node, Maybe):
        return _oa_maybe(node, custom, version, extra=extra)
    if wraps_items(node):
        return _oa_ensure_list(node, custom, version, extra=extra)
    # ``Union``/``Switch`` accept any branch (the discriminant is an optimization),
    # so they render like ``Any``, sharing its version-aware nullable handling.
    if isinstance(node, AnyValidator | UnionValidator):
        return _oa_any(list(node.validators), custom, version, extra=extra)
    if isinstance(node, SomeOf):
        return _oa_some_of(node, custom, version, extra=extra)

    collection = _oa_collection(node, custom, version)
    if collection is not None:
        return collection

    return render_typed(node)


def _oa_some_of(
    node: SomeOf, custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any]:
    r"""Render a SomeOf for the counts OpenAPI can express, else an open schema.

    Exactly one branch (``min == max == 1``) is ``oneOf``, at least one
    (``min == 1``, ``max`` the branch count) is ``anyOf``, and every branch
    (``min == max == count``) is ``allOf``; any other count widens to open.

    ``oneOf`` is only right when every branch rendered exactly. A branch that came
    out wider than its validator can match a value another branch matches too, and
    ``oneOf`` would then reject a value exactly one validator accepts. Exactly one
    then renders as ``anyOf``, which is wider and never rejects such a value. A
    branch with a named narrowing does the same from the other side: ``enum: [1]``
    turns ``true`` away where ``In([1])`` takes it (and a ``pattern``'s ASCII
    ``\d`` turns ``"٣"`` away), so a second branch that takes ``true`` matches
    alone, and ``oneOf`` accepts what the validator counted twice.
    """
    before = inexact_renderings()
    # Before the branches render, so the custom hook's answers on the way to a
    # converter are kept for them.
    converted = first_branch_converting(node)
    branches = [
        _oa(validator, custom, version, extra=extra) for validator in node.validators
    ]
    count = len(branches)

    chained = some_of_as_a_pipeline(
        node, branches, extra, converted=converted, widen=_open
    )
    if chained is not None:
        return chained

    if node.min_valid == node.max_valid == 1:
        if count > 1 and inexact_renderings() != before:
            # Taking the fallback is a widening of its own, whatever prompted it:
            # ``anyOf`` passes a value two branches match. A branch that only
            # widened quietly, a ``format`` say, refused nothing in strict mode,
            # so this is where strict mode hears it, as in ``to_json_schema``.
            _imprecise("an exactly-one SomeOf whose branches are not all exact")
            return {"anyOf": branches}

        return {"oneOf": branches}
    if node.min_valid == 1 and node.max_valid == count:
        return {"anyOf": branches}
    if node.min_valid == node.max_valid == count:
        return {"allOf": branches}
    return _open("a SomeOf with a min/max count OpenAPI cannot express")


def _oa_collection(node: Any, custom: Any, version: str) -> dict[str, Any] | None:
    """Render the array/string collection constraints, or None if not one.

    ``contains`` and ``prefixItems`` are JSON Schema keywords OpenAPI 3.1 shares
    but 3.0 lacks (and misreads), so on 3.0 the positional/contains constraint is
    dropped rather than emitted in a form a 3.0 consumer breaks on. Dropping it
    widens the document, so it goes through the usual report and ``strict=True``
    says so instead of quietly handing back a looser array.
    """
    if isinstance(node, Unique):
        # Without an ``All`` around it nothing says what the items are (see
        # ``_oa_all_part``).
        _imprecise(UNIQUE_REASON)
        return {"type": "array", "uniqueItems": True}
    if isinstance(node, Contains):
        if version == _V3_1:
            return {
                "type": "array",
                "contains": _oa(node.item, custom, version),
            }
        _open("a Contains on OpenAPI 3.0, which has no contains keyword")
        return {"type": "array"}
    if isinstance(node, ExactSequence):
        # An empty sequence has no position to describe, and ``prefixItems`` must
        # hold at least one schema. On 3.1 ``items: false`` closes the array, also
        # when a ``Length`` beside it in an ``All`` rewrites the length keywords.
        count = len(node.validators)
        if not count and version == _V3_1:
            return {"type": "array", "items": False, "minItems": 0, "maxItems": 0}
        if version == _V3_1:
            prefix = _oa_positions(node.validators, custom, version)
            return {"type": "array", "prefixItems": prefix, "items": False}
        # The per-position types need prefixItems, but the length the sequence
        # pins is plain minItems/maxItems, so that much survives.
        if count:
            _open("the per-position types of an ExactSequence on OpenAPI 3.0")
        return {"type": "array", "minItems": count, "maxItems": count}
    if isinstance(node, Duration | AsTimedelta):
        return string_format("duration")
    return None


def _oa_decoded(node: Any, custom: Any, version: str) -> dict[str, Any] | None:
    """Render a validator ``from_json_schema`` builds, or None if not one.

    Each re-emits the keyword it was decoded from (see ``decoded_renderer``), so
    a document read back in goes out again with its constraints, as it does
    through ``to_json_schema``. A recursive ``$ref`` is the one exception, and
    opens.
    """
    renderer = decoded_renderer(node)
    if renderer is None:
        return None

    return renderer(node, _oa_dialect(custom, version))


def _oa_dialect(custom: Any, version: str) -> DecodedDialect:
    """Say how ``to_openapi`` renders the parts of a node the decoder built.

    Built per node, since a child renders with the serializer and the version of
    the call. OpenAPI 3.0 has no ``const`` and none of the 2019-09 array
    keywords, so it gets the one-member enum and the wider forms.
    """

    def subschema(child: Any) -> dict[str, Any]:
        return _oa(child, custom, version)

    def negated(child: Any) -> dict[str, Any]:
        # Null is admitted here rather than in the final pass, so a child that
        # widens doing it (3.0 spells null as a nullable object) opens the
        # negation instead of narrowing it.
        return cast("dict[str, Any]", _admit_null(subschema(child), version))

    def positions(node: Any) -> list[dict[str, Any]]:
        return _oa_positions(node.validators, custom, version)

    def tail(node: Any) -> dict[str, Any]:
        # The tail is a schema of its own too, like each position.
        return _oa_positions([node.tail], custom, version)[0]

    def enum(values: list[Any]) -> dict[str, Any]:
        return _integer_stamp_noted(_oa_enum(values), version)

    def decoded_number_type(integer: bool) -> dict[str, Any]:  # noqa: FBT001
        # A decoded ``integer`` takes ``2.0`` (the JSON Schema reading), which a
        # 3.0 ``integer`` turns away, the same narrowing as an integer enum.
        return _integer_stamp_noted(number_type(integer), version)

    return DecodedDialect(
        name=f"OpenAPI {version}",
        modern_keywords=version == _V3_1,
        subschema=subschema,
        negated=negated,
        # The wrapper compiles its contents under its own policy, so the
        # enclosing one stops here.
        scoped=partial(
            _oa_all_part, custom=custom, version=version, extra=PREVENT_EXTRA
        ),
        positions=positions,
        tail=tail,
        enum=enum,
        const=partial(_oa_const, version=version),
        number_type=decoded_number_type,
        widen=_open,
        imprecise=_imprecise,
    )


def _oa_positions(
    validators: Iterable[Any], custom: Any, version: str
) -> list[dict[str, Any]]:
    """Render the positions of a fixed-length array, each a scope of its own.

    Every position is validated as a schema in its own right, so a ``Self`` in
    one refers to that position alone, never to a neighbour or the whole array.
    """
    return [
        hoisted_scope(partial(_oa, validator, custom, version))
        for validator in validators
    ]


def _oa_const(value: Any, version: str) -> dict[str, Any]:
    """Render a decoded ``const``: itself on 3.1, a one-member enum on 3.0.

    OpenAPI 3.0 has no ``const``. An enum of one value says the same, and goes
    through ``_oa_enum`` the way an ``Equal`` does.
    """
    if version != _V3_1:
        return _integer_stamp_noted(_oa_enum([value]), version)

    safe = json_safe(value)
    if safe is UNREPRESENTABLE:
        return _open("a const value with no OpenAPI form")

    return {"const": safe}


def _listed(part: dict[str, Any], parts: list[dict[str, Any]]) -> bool:
    """Whether an equal part of the same kind is among ``parts`` already.

    The kind counts: the built-in bounds of a ``Length`` and a
    ``custom_serializer`` answer can look alike and still render differently.
    """
    return any(
        type(other) is type(part) and _json_equal(other, part) for other in parts
    )


def _oa_all(
    node: All[Any],
    custom: Any,
    version: str,
    *,
    extra: ExtraPolicy,
    chain: UniqueChain | None = None,
) -> dict[str, Any]:
    """Merge an All's parts, falling back to allOf when keys conflict.

    ``chain`` is what the parts before this ``All`` did to the items, when it is
    a part of another: its own parts carry on in the same chain (see
    ``UniqueChain``).
    """
    validators = list(node.validators)
    # A leading EnsureList says nothing on its own; what it means is the extra
    # branches below, so it is read from there rather than converted and lost.
    # The custom hook still gets first refusal: an override for that node is the
    # caller's answer, not ours. A subclass with its own ``__call__`` is not read
    # as one: it is converted like any other part, and ``_oa`` widens it.
    # A head that describes itself as an EnsureList is read as that one.
    first = validators[0] if validators else None
    first_rendered = encoded_as(first)
    head = (
        first
        if isinstance(first_rendered, EnsureList)
        and overridden_base(first_rendered) is None
        else None
    )
    # One visit per node: ask the hook once and keep what it said, rather than
    # asking again while converting the member it claimed.
    claimed = claimed_on_the_way(head, custom) if head is not None else None
    leading = head is not None and claimed is None

    rest = validators[1:] if head is not None else validators
    # ``EnsureList(item)`` at the head is ``EnsureList()`` and then ``[item]``:
    # its items run first, so they count as the first part of the pipeline.
    items_head = first_rendered if leading and wraps_items(first_rendered) else None
    pipeline = [items_head, *rest] if items_head is not None else rest
    # A part after one that drops keys validates a value the document never
    # sees, so it has no rendering against the input; it is left out.
    cut = first_part_dropping_keys(pipeline, extra)
    if cut is not None:
        _open("the parts of an All after one that drops keys")
        pipeline = pipeline[: cut + 1]
    # The same goes for the parts after one that wraps the value in a list or
    # drops items from it: they see the list it made, never the input.
    reshaped = first_part_reshaping_list(pipeline, items_head=items_head is not None)
    if reshaped is not None:
        _open("the parts of an All after one that makes or thins out a list")
        pipeline = pipeline[: reshaped + 1]
    rest = pipeline[1:] if items_head is not None else pipeline

    chain = chain if chain is not None else UniqueChain()
    listed = None
    if items_head is not None:
        # A head read through its description renders its item with that
        # description still in force, as rendering it in place would.
        with describing_chain(first):
            listed = _oa_listed_items(items_head, custom, version, extra=extra)
        chain.follow([items_head.validator])
        if items_head is not first:
            chain.changed = True
    parts = pipeline_parts(
        rest,
        custom,
        render=partial(
            _oa_all_part, custom=custom, version=version, extra=extra, chain=chain
        ),
        widen=_open,
        after_a_part=head is not None or follows_a_part(node),
        items_described=items_head is not None or claimed is not None,
    )
    if claimed is not None:
        parts.insert(0, claimed)
    if listed is not None:
        parts.insert(0, listed)
    # A part with its own ``__call__`` never reaches ``_oa_all_part``, and nobody
    # knows what it hands on, so a ``Unique`` after this ``All`` has no say.
    if any(overridden_base(encoded_as(member)) is not None for member in rest):
        chain.changed = True

    # Keywords scoped to one type stay out of the merge until it is done. The
    # merge types bare bounds as a number and spreads bare length bounds over
    # every sized type. Both would reject the values these keywords let pass.
    scoped = [part for part in parts if isinstance(part, TypeScoped)]
    unscoped = [part for part in parts if not isinstance(part, TypeScoped)]
    rendered = _oa_merge_parts(unscoped, version, leading=leading)

    # After a leading EnsureList the schema checks these on the wrapped list,
    # while beside the alternatives it offers they would check the value as
    # sent: a ``contains`` would let the scalar 2 pass that ``[2]`` fails. They
    # are left out instead, which only widens.
    if leading and scoped:
        _imprecise("a keyword scoped to one type after a leading EnsureList")
        return rendered

    return _with_type_scoped(rendered, scoped)


def _oa_merge_parts(
    parts: list[dict[str, Any]], version: str, *, leading: bool
) -> dict[str, Any]:
    """Merge the rendered parts of an All into one schema, or an allOf on a conflict.

    Agreement is judged under JSON's type model, as ``to_json_schema`` judges it:
    ``enum: [1]`` and ``enum: [true]`` are different there, however Python
    compares them, so they keep their own branches.
    """
    # A part that turns null away decides null for the whole ``All``, so the
    # other parts no longer need to admit it. Their ``nullable`` would otherwise
    # keep them apart under ``allOf`` below, and a decoded nullable enum
    # (``Maybe(All(enum, type))``) would come back in a larger form every trip.
    if any(_shuts_out_null(part) for part in parts):
        parts = [_without_null(part) for part in parts]

    # A ``dict`` part says "an object" and nothing more. Beside a part that is an
    # object itself, that adds nothing, and its ``additionalProperties: true``
    # would only clash with a closed mapping's. Anywhere else it is what types
    # the merge: ``All(dict, Length(min=1))`` takes objects alone.
    absorbs_open_object = any(
        part.get("type") == "object" and part != _OPEN_OBJECT for part in parts
    )

    merged: dict[str, Any] = {}
    all_of: list[dict[str, Any]] = []
    fallback = False

    for part in parts:
        # An empty part says nothing, except a ``Range`` with only an infinite
        # bound: it renders no keyword, yet still turns every non-number away,
        # and ``settle_bounds`` has to see it to type the merge.
        compares = isinstance(part, RawNumber) and part.compares
        if (not part and not compares) or _listed(part, all_of):
            continue
        if absorbs_open_object and part == _OPEN_OBJECT:
            continue
        if any(
            not _json_equal(part[key], merged[key])
            for key in part.keys() & merged.keys()
        ):
            fallback = True
        all_of.append(part)
        if not fallback:
            merged.update(part)

    # ``nullable`` says "this part, or null", about the part as a whole. Merged
    # into one schema it would speak for the other parts too, which may not take
    # null, or leave their keywords shutting null out again. Kept apart under
    # ``allOf``, each part admits null on its own terms.
    if len(all_of) > 1 and any("nullable" in part for part in all_of):
        fallback = True

    if fallback:
        # A bare part waits for a sibling to type it. With no merge there is no
        # sibling, so it takes the form it has on its own.
        all_of = [standalone(part) for part in all_of]
        return _widen_for_ensure_list({"allOf": all_of}, version, leading=leading)

    settled = drop_unfit_default(settle_bounds(merged, all_of))
    return _widen_for_ensure_list(settled, version, leading=leading)


def _shuts_out_null(part: dict[str, Any]) -> bool:
    """Whether a rendered part turns null away, whatever its siblings say.

    A named type other than null does, unless the part is ``nullable``.
    """
    part_type = part.get("type")
    return (
        isinstance(part_type, str)
        and part_type != "null"
        and part.get("nullable") is not True
    )


def _without_null(part: dict[str, Any]) -> dict[str, Any]:
    """Drop what a nullable enum part does to admit null, keeping its other members.

    Only for an ``All`` that turns null away elsewhere, so the part keeps every
    value it took apart from null. An enum of null alone, or the nullable object
    3.0 spells null with, is left taking nothing.

    Any other nullable part stays as it is and keeps its own ``allOf`` branch:
    without its flag, an open nullable object would drop out of the merge
    altogether, and the object it asked for with it.
    """
    if isinstance(part, _NullOn30):
        return dict(_NOTHING)

    enum = part.get("enum")
    if part.get("nullable") is not True or not isinstance(enum, list):
        return part

    members = [member for member in enum if member is not None]
    if not members:
        return dict(_NOTHING)

    stripped = {key: value for key, value in part.items() if key != "nullable"}
    stripped["enum"] = members
    return stripped


def _with_type_scoped(
    rendered: dict[str, Any], scoped: list[TypeScoped]
) -> dict[str, Any]:
    """Add the type-scoped keywords of an All to the rest of it, once merged.

    Keywords in one schema all hold at once, and these hold for their own type
    only, so they join the rest as they are. One the rest already carries with
    another value keeps its own ``allOf`` branch instead. The result stays
    type-scoped, so nothing above stamps a type on the bounds it carries.
    """
    if not scoped:
        return rendered

    merged = TypeScoped(rendered)
    for part in scoped:
        if any(
            not _json_equal(part[key], merged[key])
            for key in part.keys() & merged.keys()
        ):
            branches = [branch for branch in (rendered, *scoped) if branch]
            return TypeScoped({"allOf": branches})

        merged.update(part)

    return merged


def _oa_ensure_list(
    node: EnsureList[Any], custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any]:
    """Render an ``EnsureList(item)``: one item, a list of them, or null.

    It accepts exactly what ``All(EnsureList(), [item])`` accepts, so it renders
    the way that does, through the same merge.
    """
    listed = _oa_listed_items(node, custom, version, extra=extra)
    return _oa_merge_parts([listed], version, leading=True)


def _oa_listed_items(
    node: EnsureList[Any], custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any]:
    """Render the list an ``EnsureList(item)`` validates: an array of the item.

    The item is a schema of its own, which a ``Self`` inside it refers to, so it
    is rendered as one scope, as a ``Maybe`` renders what it wraps. The engine
    rebinds the item under the enclosing extra policy, so it renders under it.
    """
    render_item = partial(_oa, node.validator, custom, version, extra=extra)
    return {"type": "array", "items": hoisted_scope(render_item)}


def _widen_for_ensure_list(
    merged: dict[str, Any], version: str, *, leading: bool
) -> dict[str, Any]:
    """Offer the forms a leading ``EnsureList`` wraps, beside the list itself.

    Only a leading one counts: a later ``EnsureList`` wraps a value the members
    before it already judged unwrapped, which is a different schema and is
    converted like any other part.
    """
    if not leading:
        return merged

    derived = ensure_list_branches(merged, null_is_a_type=version == _V3_1)
    if derived is None:
        # The wrapping accepts values this array alone would reject, so handing
        # the array back would be narrower than the schema. Widening is the
        # contract for what cannot be rendered, and strict mode says so. No
        # branch at all is a different answer: the array already says
        # everything, and nothing was lost.
        return _open("a leading EnsureList over this list")

    branches, accepts_null, exact = derived
    if not exact:
        # The branch stands, taking the one value 3.0 gives no way to rule out.
        # Wider than the schema is the direction the contract allows, but it is
        # not the whole truth and strict says so.
        _imprecise("the scalar form a leading EnsureList wraps")
    if accepts_null and version == _V3_1:
        branches = [*branches, {"type": "null"}]

    if not branches:
        # Nothing stands beside the array, so a bare nullable flag says the rest.
        return {**merged, "nullable": True} if accepts_null else merged

    rendered: dict[str, Any] = {"anyOf": [*branches, merged]}
    if accepts_null and version != _V3_1:
        # 3.0 has no null type, so null rides on the schema as the flag it is,
        # the way a nullable Any already renders there. Beside other branches
        # that flag becomes a branch of its own, and the only shape 3.0 has for
        # one is a nullable object, which lets every object through as well. The
        # document is wider than the schema from there on, so strict says so.
        _open("null beside other branches on OpenAPI 3.0, which has no null type")
        rendered["nullable"] = True
    return rendered


def _oa_range(node: Clamp | Range, version: str) -> dict[str, Any]:
    """Render a Range or Clamp as OpenAPI numeric bounds (Clamp is inclusive).

    OpenAPI 3.0 (Draft 4) spells an exclusive bound as a boolean flag beside the
    inclusive keyword (``minimum`` plus ``exclusiveMinimum: true``); 3.1 (JSON
    Schema) uses the numeric ``exclusiveMinimum`` form. A non-numeric bound (a
    ``datetime``, say) has no OpenAPI numeric keyword, so it is omitted: a
    widening, which strict mode refuses. A ``bool`` bound becomes the number it
    compares as.
    """
    result: dict[str, Any] = {}
    min_exclusive = isinstance(node, Range) and not node.min_included
    max_exclusive = isinstance(node, Range) and not node.max_included
    minimum, maximum, lost = numeric_bounds(node.min, node.max)
    if minimum is not None:
        result.update(
            _oa_bound("minimum", minimum, exclusive=min_exclusive, version=version)
        )
    if maximum is not None:
        result.update(
            _oa_bound("maximum", maximum, exclusive=max_exclusive, version=version)
        )

    if lost:
        _imprecise(f"a bound with no JSON number form in {node!r}")

    return result


def _oa_bound(
    key: str,
    value: float,
    *,
    exclusive: bool,
    version: str,
) -> dict[str, Any]:
    """Render one numeric bound in the version's exclusive form."""
    exclusive_key = "exclusiveMinimum" if key == "minimum" else "exclusiveMaximum"
    if not exclusive:
        return {key: value}
    if version == _V3_1:
        return {exclusive_key: value}
    # OpenAPI 3.0: the boolean flag beside the inclusive bound.
    return {key: value, exclusive_key: True}


def _oa_all_part(
    validator: Any,
    custom: Any,
    version: str,
    *,
    extra: ExtraPolicy,
    chain: UniqueChain | None = None,
) -> dict[str, Any]:
    """Render one part of an All for the merge, following it in the chain.

    A ``Length``, ``NonEmpty``, ``Range``, ``Clamp`` or ``MultipleOf`` goes in
    bare: a sibling may supply the type, and ``settle_bounds`` types whatever it
    leaves. A ``Unique`` is judged by what the parts before it did to the items (see
    ``UniqueChain``), and a nested ``All`` carries on in the same chain, since it
    is the same pipeline as its parts in place. A ``custom_serializer`` still
    gets the first say, as in ``_oa``, and a described part then renders as its
    description would in its place. A subclass with its own ``__call__`` never
    gets here: ``pipeline_parts`` widens it.
    """
    chain = chain if chain is not None else UniqueChain()
    # A description is only there when the custom hook deferred on the node.
    description = description_of(validator)
    if description is not None:
        with describing(validator):
            rendered = _oa_all_part(
                description, custom, version, extra=extra, chain=chain
            )
        # The description says what the part hands on, not that it keeps the
        # items it got, so a ``Unique`` after it has no exemption to claim.
        chain.changed = True
        return rendered

    if not (is_bounds_validator(validator) or isinstance(validator, Unique | All)):
        rendered = _oa(validator, custom, version, extra=extra)
        chain.follow(validator)
        return rendered

    override = custom_field(validator, custom)
    if override is not None:
        return override

    if isinstance(validator, All):
        return _oa_all(validator, custom, version, extra=extra, chain=chain)

    if isinstance(validator, Unique):
        if not chain.exempts_unique(custom):
            _imprecise(UNIQUE_REASON)
        return {"type": "array", "uniqueItems": True}

    chain.follow(validator)
    return cast(
        "dict[str, Any]", bare_bounds(validator, partial(_oa_range, version=version))
    )


def _oa_in(node: In, version: str) -> dict[str, Any]:
    """Render an ``In`` as an enum, unless its options widen what it accepts.

    ``fold_case`` and ``space`` normalize the value and the string members before
    comparing, so an enum of the exact members would reject a spelling the
    validator accepts. Such an ``In`` widens to what is certain: a string when every
    member is one, anything otherwise. Strict mode refuses the widening like any
    other. Options that cannot matter (no string member) keep the exact enum.

    An ``In`` with no members accepts nothing. OpenAPI 3.0 wants at least one
    member in an enum, so there it takes the version's own spelling of nothing.
    """
    members = ordered_values(node.container)
    if not members and version != _V3_1:
        return cast("dict[str, Any]", _oa_nothing(version))

    if not membership_normalizes_strings(node, members):
        note_cross_type_narrowing(compared_members(node.container, members))
        return _integer_stamp_noted(_oa_enum(members), version)

    _open("an In that normalizes the case or spacing of its string members")
    if only_string_members(members):
        return {"type": "string"}

    return {}


def _oa_not_in(node: NotIn) -> dict[str, Any]:
    """Render a ``NotIn`` as a ``not`` over the members a JSON value can equal.

    A member whose JSON form no longer equals it (a tuple rendered as a list, say)
    is left out: the validator accepts that list, so excluding it would reject a
    valid value. Leaving a member out widens, which strict mode refuses.

    What Python equates across types is excluded too: ``NotIn([1])`` rejects
    ``True``, so the ``not`` lists ``true`` beside ``1`` (see
    ``with_cross_type_twins``). A list or a dict with such a twin inside keeps
    only its own form, which lets its twins through, and that is reported.

    The enum goes under the ``not`` without a type. There a type only shrinks
    what is excluded: ``type: integer`` would let ``1.0`` through on 3.0, which
    does not count it as an integer, where ``NotIn([1])`` rejects it.
    """
    members = ordered_values(node.container)
    excluded = members_a_json_value_can_equal(members)
    if len(excluded) != len(members):
        _open("a NotIn member that no JSON value equals")

    # Nothing to exclude accepts everything, which is the empty schema. An empty
    # enum under the ``not`` would say the same, and is no OpenAPI 3.0 schema.
    if not excluded:
        return {}

    excluded, complete = with_cross_type_twins(excluded)
    if not complete:
        _imprecise("a NotIn member holding a value Python equates across types")

    enum = _oa_enum(excluded)
    enum.pop("type", None)
    return {"not": enum} if enum else {}


def _oa_scalar_type(member: Any) -> str | None:
    """Name the OpenAPI scalar type of an enum member, or ``None`` if it has none.

    A subclass counts as its base, so a ``StrEnum`` member is a string and an
    ``IntEnum`` member an integer. ``bool`` is asked before ``int``, which it
    subclasses.
    """
    for scalar, name in _OPENAPI_TYPES.items():
        if isinstance(member, scalar):
            return name

    return None


def _integer_stamp_noted(rendered: dict[str, Any], version: str) -> dict[str, Any]:
    """Count an OpenAPI 3.0 ``type: integer`` as a cross-type narrowing.

    The stamp beside an enum is kept for voluptuous-openapi parity, but on 3.0
    ``integer`` does not take ``2.0``, which ``In([2])`` does (``2 == 2.0``).
    That is a narrowing of every integral member, not only of ``0`` and ``1``, so
    it is counted outright, and a ``not`` or an exactly-one around it hears it. A
    decoded ``integer`` narrows the same way: it takes ``2.0``, as JSON Schema
    reads ``integer``. On 3.1, which is JSON Schema 2020-12, ``integer`` takes
    ``2.0``, so nothing is turned away.
    """
    if version != _V3_1 and rendered.get("type") == "integer":
        count_polarity_narrowing()

    return rendered


def _oa_enum(values: list[Any]) -> dict[str, Any]:
    """Render an enum (from In or an Enum type), keeping any null member.

    Null stays *in* the enum (``nullable: true`` admits the null type, not a value
    outside the enumerated set), and a ``nullable`` flag is added on 3.0 so the
    null type passes too (``_admit_null`` rewrites it for 3.1). A single member
    type labels the enum; a mixed-type enum (``In(["a", 1])``) is left untyped so
    it accepts every listed value rather than mislabel by the first member.
    """
    has_null = False
    cleaned: list[Any] = []
    for value in ordered_values(values):
        if value is None or value is _NONE_TYPE:
            has_null = True
            continue
        # An enum member with no JSON form (a ``datetime``, an ``Enum``) is
        # rendered JSON-safe. A member with no representation at all (``bytes``)
        # drops the whole enum to open rather than leak an unserializable value.
        safe = json_safe(value)
        if safe is UNREPRESENTABLE:
            # In strict mode this lossy drop is an error; otherwise keep any
            # nullability the enum still carries.
            _open("an enum member with no OpenAPI form")
            return {"nullable": True} if has_null else {}
        cleaned.append(safe)

    # OpenAPI requires enum members to be unique, so drop duplicates the container
    # may hold (``In([0, 0])``), keeping first-seen order.
    cleaned = _dedup_preserving_order(cleaned)
    result: dict[str, Any] = {}
    # A type is only true when every member shares it. A list or a dict member has
    # no scalar type at all, and stamping one would reject it.
    member_types = {_oa_scalar_type(member) for member in cleaned}
    if len(member_types) == 1 and (member_type := member_types.pop()) is not None:
        result["type"] = member_type
    result["enum"] = [*cleaned, None] if has_null else cleaned
    if has_null:
        result["nullable"] = True
    return result


class _NullOn30(dict[str, Any]):
    """The nullable object ``_oa_null`` spells null with on OpenAPI 3.0.

    A type of its own, so an ``All`` merge knows this part stands for null alone.
    A ``custom_serializer`` can return the same keywords for a nullable object,
    and that one takes every object as well, so the contents cannot tell.
    """


def _oa_null(version: str) -> dict[str, Any]:
    """Render ``None`` per the OpenAPI version.

    3.0 has no null type. Its spelling is a nullable object, which lets every
    object through as well, so it is recorded as a widening: a ``oneOf`` around it
    would otherwise count an object twice.
    """
    if version == _V3_1:
        return {"type": "null"}

    note_widening()
    return _NullOn30(
        {"type": "object", "nullable": True, "description": "Must be null"}
    )


def _oa_any(
    validators: list[Any], custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any]:
    """Render an Any (or Maybe), a faithful port of voluptuous-openapi's Any block.

    On 3.0 a top-level ``None`` becomes the ``nullable`` flag; on 3.1 it stays a
    ``{"type": "null"}`` branch. Branches are flattened, de-duplicated (treating a
    nullable and non-nullable twin as one), and same-type enums merged.
    """
    # A branch counts as null by what it renders as, so a callable described as
    # ``None`` is the null branch it stands for.
    nullable = False
    if version == _V3_0 and any(_is_null(v) for v in validators):
        validators = [v for v in validators if not _is_null(v)]
        nullable = True

    if not validators:
        # Every branch was ``None`` (an ``Any(None, None)``), so only null is
        # accepted; an empty ``anyOf`` is invalid, so render the null schema.
        return _oa_null(version)

    branches = [
        _oa(validator, custom, version, extra=extra) for validator in validators
    ]
    return _any_of_rendered(branches, nullable=nullable)


def _oa_maybe(
    node: Maybe[Any], custom: Any, version: str, *, extra: ExtraPolicy
) -> dict[str, Any]:
    """Render a Maybe the way ``_oa_any`` renders ``Any(None, validator)``.

    The wrapped validator is a schema of its own, which a ``Self`` inside it
    refers to, so it is rendered as one scope. ``None`` is not part of it.
    Wrapping null itself renders exactly as ``Any(None, None)`` does.
    """
    if _is_null(node.validator):
        # Null or null is null alone. ``_oa_any`` says so without rendering the
        # inner one, so a custom serializer's answer for ``None`` is not asked.
        return _oa_any([None, node.validator], custom, version, extra=extra)

    render_inner = partial(_oa, node.validator, custom, version, extra=extra)
    if version == _V3_0:
        # 3.0 spells the null as the ``nullable`` flag, not as a branch.
        return _any_of_rendered([hoisted_scope(render_inner)], nullable=True)

    null = _oa(None, custom, version, extra=extra)
    return _any_of_rendered([null, hoisted_scope(render_inner)], nullable=False)


def _is_null(node: Any) -> bool:
    """Whether a node renders as null alone: ``None``, its type, or one described so."""
    rendered = encoded_as(node)
    return rendered is None or rendered is _NONE_TYPE


def _any_of_rendered(
    branches: list[dict[str, Any]], *, nullable: bool
) -> dict[str, Any]:
    """Combine rendered ``Any`` branches, flattened, de-duplicated and collapsed."""
    if len(branches) == 1:
        result = branches[0]
        if nullable:
            result["nullable"] = True
        return result

    any_of, nested_nullable = _flatten_any(branches)
    nullable = nullable or nested_nullable

    return _collapse_any(_dedup_any(any_of), nullable=nullable)


def _flatten_any(any_of: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Inline nested anyOf entries, reporting whether any carried ``nullable``."""
    flattened: list[dict[str, Any]] = []
    nullable = False

    for item in any_of:
        # Only a branch that is nothing but an ``anyOf`` (and maybe nullable)
        # unfolds: a keyword beside it holds for every inner branch, and would be
        # lost once they stand on their own.
        if item.get("anyOf") and item.keys() <= {"anyOf", "nullable"}:
            flattened.extend(item["anyOf"])
            nullable = nullable or bool(item.get("nullable"))
        else:
            flattened.append(item)

    return flattened, nullable


def _dedup_preserving_order(values: list[Any]) -> list[Any]:
    """Drop duplicate enum values by equality, keeping first-seen order.

    The order is part of the document: a consumer that caches on it, an LLM tool
    definition for one, must get the same bytes on every run. A set would drop the
    duplicates too, but hands the members back in an order that changes from one
    process to the next.

    Members compare the way JSON compares them, since a JSON consumer reads the
    enum: ``1`` and ``true`` are two members there, however Python compares
    them, and an enum decoded from a document holds both. Each member reduces to
    a hashable key that keeps that apart, in one pass. A member with no such key
    falls back to comparing it with the ones kept so far.
    """
    result: list[Any] = []
    seen: set[Any] = set()
    for value in values:
        try:
            key = _unique_key(value)
            duplicate = key in seen
            seen.add(key)
        except TypeError:
            duplicate = any(_json_equal(value, kept) for kept in result)

        if not duplicate:
            result.append(value)

    return result


def _dedup_any(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """De-duplicate branches, unifying nullable twins and merging same-type enums.

    Branches compare under JSON's type model: ``enum: [1]`` and ``enum: [true]``
    are two branches, however Python compares them.
    """
    out: list[dict[str, Any]] = []
    for item in items:
        if _equal_branch(item, out) is not None:
            continue
        probe = dict(item)
        if item.get("nullable"):
            probe.pop("nullable")
            twin = _equal_branch(probe, out)
            if twin is not None:
                twin["nullable"] = True
                continue
        probe["nullable"] = True
        if _equal_branch(probe, out) is not None:
            continue
        twin = _enum_twin(item, out)
        if twin is not None:
            if item.get("nullable"):
                twin["nullable"] = True
            # voluptuous-openapi merges these through a set, so its member order
            # is whatever that process hashed to. Declaration order holds the
            # same members and is the same every time.
            twin["enum"] = _dedup_preserving_order(twin["enum"] + item["enum"])
            continue
        out.append(item)

    return out


def _equal_branch(
    item: dict[str, Any], branches: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Return the branch that JSON-equals ``item``, or None if there is none."""
    return next((branch for branch in branches if _json_equal(item, branch)), None)


def _collapse_any(any_of: list[dict[str, Any]], *, nullable: bool) -> dict[str, Any]:
    """Collapse a de-duplicated anyOf to one entry where possible, applying nullable."""
    null_count = sum(1 for item in any_of if item.get("nullable") is True)
    if nullable or null_count > 1:
        nullable = True
        any_of = [
            {key: value for key, value in item.items() if key != "nullable"}
            for item in any_of
        ]

    result: dict[str, Any] = any_of[0] if len(any_of) == 1 else {"anyOf": any_of}
    if nullable:
        result["nullable"] = True
    return result


def _enum_twin(
    item: dict[str, Any],
    merged: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Find an already-merged entry whose enum this item's can join, if any.

    A *non-empty* enum is required on both sides, matching voluptuous-openapi's
    truthiness check (an empty enum, as ``In([None])`` produces, never merges).
    """
    if not item.get("enum"):
        return None
    for candidate in merged:
        if candidate.get("enum") and _json_equal(
            _beside_enum(candidate), _beside_enum(item)
        ):
            return candidate
    return None


def _beside_enum(branch: dict[str, Any]) -> dict[str, Any]:
    """Everything a branch asserts next to its enum, apart from ``nullable``.

    Two enum branches merge into one only when the rest agrees: under one
    ``minimum: 2``, the ``0`` of ``enum: [0]`` would no longer pass. A
    ``nullable`` on either side carries over to the merge, which stays exact.
    """
    return {
        key: value for key, value in branch.items() if key not in ("enum", "nullable")
    }


def _oa_type(node: Any, version: str) -> dict[str, Any] | None:
    """Render a Python type as an OpenAPI Schema object, or None if it is not one."""
    if is_one_of(node, _OPENAPI_TYPES):
        return {"type": _OPENAPI_TYPES[node]}

    if isinstance(node, type):
        if node is dict:
            return dict(_OPEN_OBJECT)
        if node in (list, set, tuple):
            return {"type": "array", "items": {}}
        if issubclass(node, Enum):
            values = [item.value for item in node]
            note_cross_type_narrowing(values)
            return _integer_stamp_noted(_oa_enum(values), version)
        if node is _NONE_TYPE:
            return _oa_null(version)

    if node is object:
        # ``object`` accepts any value at all, which only the empty schema says. It
        # is not a JSON object: rendering it as one (as voluptuous-openapi does)
        # rejects the ``1``, ``"x"``, ``[1]`` and ``None`` the validator accepts.
        return {}
    return None
