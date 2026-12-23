"""The JSON Schema decoder: ``from_json_schema`` and ``from_openapi``.

``from_json_schema`` builds a ``Schema`` from a JSON Schema dictionary, for the
constructs that map cleanly. ``from_openapi`` is the same decoder with the
OpenAPI 3.0 extras (the ``nullable`` keyword).

The decoder resolves a local ``$ref`` (a JSON pointer, or a plain-name
``$anchor``) against the document, memoizing each target so a reference that
cycles back into a node still being built ties the knot on that node, turning a
recursive schema into a recursive validator instead of looping. The validators
it builds where probatio has none that fits live in ``_nodes``.
"""

from __future__ import annotations

import contextlib
import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

from probatio.codecs._regex_safety import is_catastrophic
from probatio.codecs._shared import compile_ecma_pattern
from probatio.codecs.jsonschema._nodes import (
    _JSON_INTEGER,
    _JSON_NUMBER,
    _ContainsCount,
    _DeferredRef,
    _JsonConst,
    _JsonDateTime,
    _JsonEnum,
    _JsonMultipleOf,
    _JsonPattern,
    _JsonPrefixItems,
    _JsonTime,
    _JsonUnique,
    _Not,
    _WhenType,
)
from probatio.error import Invalid, SchemaError
from probatio.markers import (
    Forbidden,
    Inclusive,
    Marker,
    Optional,
    Required,
    Secret,
)
from probatio.schema import ALLOW_EXTRA, PREVENT_EXTRA, Schema
from probatio.validators import (
    UUID,
    All,
    Base64,
    Date,
    Email,
    Equal,
    ExactSequence,
    Hostname,
    In,
    IPv4Address,
    IPv6Address,
    Length,
    Maybe,
    MultipleOf,
    Range,
    RequiredWith,
    SomeOf,
    Url,
)
from probatio.validators import Any as AnyValidator

# The deepest a decoded JSON Schema may nest. Generous for any real schema (which
# rarely nests past a handful of levels), but low enough that even the most
# stack-hungry decode path (a typeless ``contains`` chain, which spends several
# frames per level) stays well under Python's recursion limit rather than leaking
# a RecursionError before this guard fires.
_MAX_SCHEMA_DEPTH = 100


# How far a ``const`` or ``enum`` value that holds one container in several
# places may expand when written out, measured as ``_json_size`` measures. A
# document parsed from JSON shares nothing and is never measured; one built in
# Python, or loaded from YAML with anchors, can name a container twice at every
# level and so stand for far more data than it holds. The checks built from the
# value compare it and print it in full.
_SHARED_LITERAL_SIZE_LIMIT = 100_000


# JSON Schema "format" values that map to a built probatio string validator.
# Email/Url are factories (like voluptuous), so they are called once here.
_FROM_FORMATS: dict[str, Any] = {
    "email": Email(),
    "uri": Url(),
    "url": Url(),
    "date-time": _JsonDateTime(),
    "date": Date(),
    "time": _JsonTime(),
    "ipv4": IPv4Address(),
    "ipv6": IPv6Address(),
    "uuid": UUID(),
    "hostname": Hostname(),
}


# JSON Schema scalar types that map to a fixed probatio fragment. ``null`` maps
# to the ``NoneType`` type check, not the bare ``None`` schema: ``None`` is also
# the "no facet" sentinel the facet collector drops, so a bare ``{"type": "null"}``
# would otherwise lose its constraint and widen to accept anything. A type check
# also admits exactly ``None``, where an equality check (``Literal(None)``) would
# admit any value whose ``__eq__`` claims to be it.
_SIMPLE_TYPES: dict[str, Any] = {"boolean": bool, "null": type(None)}


# How many branches and name entries ``_branch_names`` may visit in one decode,
# across every closed object in it. Each closed object walks its own branch
# closure, so an untrusted document that shares one large ``allOf`` between
# thousands of objects would cost the product of the two. Real documents use a
# tiny fraction of this. Once it runs out, a closed object beside a combinator
# reads open: that is what the spec says anyway, so it costs strictness, never
# correctness.
_BRANCH_NAME_BUDGET = 100_000


@dataclass
class _Decode:
    """The context threaded through a decode: the root, mode, and ref cache."""

    root: dict[str, Any]
    openapi: bool
    # The OpenAPI Components Object a ``#/components/schemas/...`` reference
    # resolves against, when the caller passed one (see ``from_openapi``).
    components: dict[str, Any] | None = None
    # Keyed by the pointer *and* both modes below: one target decodes differently
    # inside and outside a combinator, so a decode made for one must never be
    # handed to the other.
    refs: dict[tuple[str, bool, bool], _DeferredRef] = field(default_factory=dict)
    # Every pointer resolved so far, to its target. ``_branch_names`` follows the
    # same references once per closed object, and resolving costs the length of
    # the pointer; a lookup of a string Python has hashed before costs nothing.
    targets: dict[str, Any] = field(default_factory=dict)
    # Every ``$anchor`` in the document, indexed on the first reference to one
    # (see ``_anchor_index``), so each further one is a lookup.
    anchors: dict[str, list[tuple[Any, bool]]] | None = None
    # The anchor names a ``$ref`` under a nested ``$id`` points at, built with
    # ``anchors``. Such a reference means an anchor of that nested resource.
    nested_anchor_refs: frozenset[str] = frozenset()
    # Whether objects decode open: true anywhere inside an ``allOf``, ``anyOf``,
    # ``oneOf`` or ``not`` subtree (see ``_from_node``).
    open_objects: bool = False
    # Whether a property ``default`` is filled in. Not where the output feeds
    # another check: inside a combinator, or a ``$ref`` beside a keyword that
    # validates (see ``_defaults_left_out``).
    fill_defaults: bool = True
    # What is left of the work ``_branch_names`` may do in this decode, shared by
    # every closed object (see ``_BRANCH_NAME_BUDGET``).
    branch_budget: int = field(default_factory=lambda: _BRANCH_NAME_BUDGET)
    # Current nesting depth, guarded so a deeply nested untrusted schema raises a
    # clean SchemaError instead of exhausting the Python stack with RecursionError.
    depth: int = 0


def from_json_schema(schema: dict[str, Any]) -> Schema:
    """Build a ``Schema`` from a JSON Schema dictionary.

    This is the inverse of ``to_json_schema`` for the constructs that map cleanly:
    objects (with ``properties``, ``required``, ``additionalProperties``, and
    ``propertyNames``, which becomes the mapping's key validator), arrays
    (``items``, ``minItems``/``maxItems``), the primitive types, ``enum``,
    ``const``, ``anyOf``, ``allOf``, ``oneOf`` (with its exact "one branch only"
    semantics), a ``type`` array like ``["string", "null"]``, and the string and
    number constraints. A local ``$ref`` is resolved within the document, by JSON
    pointer or by ``$anchor``. A permissive keyword probatio does not model is
    ignored, so a partial schema still yields a usable validator; a *restrictive*
    one it cannot honor is refused, since
    silently dropping a constraint would widen an untrusted schema (see
    ``_UNSUPPORTED_KEYWORDS``).

    A declared ``properties`` set without ``additionalProperties`` decodes closed,
    a deliberate strict default, except inside an ``allOf``, ``anyOf``, ``oneOf``
    or ``not``, where objects read open as the spec says. A closed object beside
    such a combinator admits the names its branches declare.

    The schema may come from an untrusted source, so two safeguards apply: a
    ``pattern`` that backtracks catastrophically (a nested unbounded quantifier)
    is refused with ``SchemaError`` rather than compiled, and a document nested
    past ``_MAX_SCHEMA_DEPTH`` levels is refused rather than overflowing the
    stack. Both are conservative; an unusual but legitimate schema can trip them.
    """
    return _decode(schema, openapi=False)


def from_openapi(
    schema: dict[str, Any], *, components: dict[str, Any] | None = None
) -> Schema:
    """Build a ``Schema`` from an OpenAPI Schema object.

    The same decoder as ``from_json_schema`` plus the OpenAPI 3.0 ``nullable``
    keyword (a nullable value also accepts ``None``). The inverse of ``to_openapi``
    for the constructs that map cleanly.

    ``components`` is the OpenAPI Components Object the schema's references
    point into. A ``$ref`` to ``#/components/schemas/<name>`` resolves against
    it, from the schema and from inside a component alike; every other local
    reference resolves against the schema, as it does without it. The
    components are read like the schema: untrusted, with the same safeguards,
    and only the ones the schema reaches.
    """
    component_schemas(components)
    return _decode(schema, openapi=True, components=components)


def component_schemas(components: Any) -> dict[str, Any] | None:
    """Return the schemas an OpenAPI Components Object holds, checking its shape.

    ``None`` when there is no Components Object, and an empty dict when it has
    no ``schemas``. One shaped like no Components Object is refused with a
    ``SchemaError``. ``to_openapi`` reads its ``components`` through this too.
    """
    if components is None:
        return None

    if not isinstance(components, dict):
        message = (
            "components must be an OpenAPI Components Object (a dict), got "
            f"{type(components).__name__}"
        )
        raise SchemaError(message)

    schemas = components.get("schemas", {})
    if not isinstance(schemas, dict):
        message = (
            "components['schemas'] must map names to schemas (a dict), got "
            f"{type(schemas).__name__}"
        )
        raise SchemaError(message)

    return schemas


def _decode(
    schema: dict[str, Any],
    *,
    openapi: bool,
    components: dict[str, Any] | None = None,
) -> Schema:
    """Run a decode from the root schema, wrapping the result in a Schema.

    The schema is untrusted, and exhaustively type-checking every field of an
    arbitrary document is impractical, so the decode fails closed: a structural
    mismatch a specific check did not already catch (a bool where a list was
    expected, an unhashable ``format``, and the like) is converted to a clean
    ``SchemaError`` rather than leaking the raw ``TypeError``/``AttributeError``.
    A ``SchemaError`` a specific check raised keeps its own message.
    """
    try:
        context = _Decode(root=schema, openapi=openapi, components=components)
        node = _from_node(schema, context)
    except SchemaError:
        raise
    except (TypeError, AttributeError, KeyError, IndexError, ValueError) as exc:
        message = f"could not decode the schema; it is malformed: {exc}"
        raise SchemaError(message) from exc
    return node if isinstance(node, Schema) else Schema(node)


def _from_node(node: Any, ctx: _Decode, *, open_objects: bool = False) -> Any:
    """Convert one JSON Schema node into a probatio schema fragment, depth-guarded.

    ``open_objects`` marks a combinator branch: from there down, objects read
    open, as JSON Schema says they are. A declared ``properties`` set without
    ``additionalProperties`` decodes closed, probatio's strict default, and that
    is only safe where it narrows. Under ``not`` it flips into a widening (the
    inner schema rejects an extra key, so the negation accepts it), under
    ``oneOf`` a value both branches accept in the spec matches only one, and two
    closed ``allOf`` branches reject each other's names. So the whole subtree
    reads objects open: nested property values, items, references and deeper
    combinators included. An explicit ``additionalProperties`` keeps its meaning
    everywhere. A branch's output feeds the next check, so it fills in no
    defaults either (see ``_defaults_left_out``).

    The modes switch here rather than in a wrapper, so a combinator level costs
    no extra stack frame: the depth guard has to answer before Python's own
    recursion limit does.
    """
    outer_open, outer_fill = ctx.open_objects, ctx.fill_defaults
    if open_objects:
        ctx.open_objects, ctx.fill_defaults = True, False

    ctx.depth += 1
    try:
        if ctx.depth > _MAX_SCHEMA_DEPTH:
            message = (
                f"JSON Schema nests deeper than {_MAX_SCHEMA_DEPTH} levels; "
                "refusing to decode it"
            )
            raise SchemaError(message)
        return _build_node(node, ctx)
    finally:
        ctx.depth -= 1
        ctx.open_objects, ctx.fill_defaults = outer_open, outer_fill


@contextlib.contextmanager
def _defaults_left_out(ctx: _Decode) -> Generator[None]:
    """Decode without filling in defaults, for a node whose output feeds a check.

    ``All`` hands each facet's output to the next, so a filled-in ``default`` is
    seen by every check after it, and one ``required`` there would be met by a key
    the instance never had. Inside a combinator that is every branch; outside
    one, a ``$ref`` beside a keyword that validates (an implicit ``allOf``)
    runs first.
    """
    outer = ctx.fill_defaults
    ctx.fill_defaults = False
    try:
        yield
    finally:
        ctx.fill_defaults = outer


def _build_node(node: Any, ctx: _Decode) -> Any:
    """Convert one JSON Schema node into a probatio schema fragment.

    A node is normally an object, but JSON Schema also allows a boolean schema:
    ``true`` accepts any value, ``false`` accepts none. The ``writeOnly`` and
    (in OpenAPI mode) ``nullable`` keywords wrap whatever the node produces, so
    they apply uniformly, including to ``enum``, ``const``, ``anyOf``, ``allOf``,
    and ``$ref`` nodes.
    """
    if isinstance(node, bool):
        return object if node else In([])

    if not isinstance(node, dict):
        message = (
            f"JSON Schema node must be an object or boolean, got {type(node).__name__}"
        )
        raise SchemaError(message)

    _reject_unsupported(node)

    facets = _collect_facets(node, ctx)
    if not facets:
        result: Any = object
    elif len(facets) == 1:
        result = facets[0]
    else:
        result = All(*facets)

    if ctx.openapi and node.get("nullable") is True:
        result = Maybe(result)

    return result


def _collect_facets(node: dict[str, Any], ctx: _Decode) -> list[Any]:
    """Collect every facet of a node, to be ANDed together.

    JSON Schema keywords are conjunctive: a value must satisfy every facet
    present, including combinators, sibling types, and constraints. Dropping any
    of them would widen an untrusted schema.
    """
    # The reference is decoded last (see below), but checked first, so a broken
    # one is still the problem reported, as it is for a reference on its own.
    if "$ref" in node:
        _ref_target(node["$ref"], ctx)

    facets: list[Any] = []
    if "const" in node:
        facets.append(_from_const(node["const"]))
    if "enum" in node:
        facets.append(_from_enum(node["enum"]))
    if "not" in node:
        facets.append(_Not(_from_node(node["not"], ctx, open_objects=True)))
    if "allOf" in node:
        facets.append(_from_combinator(node["allOf"], "allOf", All, ctx))
    if "anyOf" in node:
        facets.append(_from_combinator(node["anyOf"], "anyOf", AnyValidator, ctx))
    if "oneOf" in node:
        facets.append(_from_oneof(node["oneOf"], ctx))

    typed = _typed_facet(node, ctx)
    if typed is not None:
        facets.append(typed)

    # The reference runs first, so its output feeds every other facet. It is
    # decoded last only to know whether there are any: with siblings, it must
    # not fill in defaults they would see.
    if "$ref" in node:
        if facets:
            with _defaults_left_out(ctx):
                reference = _from_ref(node["$ref"], ctx)
        else:
            reference = _from_ref(node["$ref"], ctx)
        facets.insert(0, reference)

    return facets


def _typed_facet(node: dict[str, Any], ctx: _Decode) -> Any:
    """Return the ``type``-based or standalone-constraint facet of a node, or None.

    None means a node carries neither a ``type`` nor a recognized constraint
    keyword, so a node that is only a combinator (an ``allOf`` with no sibling
    assertions) does not pick up a redundant accept-anything facet.
    """
    if "type" in node:
        return _from_typed(node, ctx)
    return _combine_constraints(node, ctx)


# Restrictive keywords probatio does not implement. Silently ignoring one would
# widen an untrusted schema (accept data the author meant to forbid), so the
# decoder fails closed and refuses the document instead.
_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "if",
        "patternProperties",
        # ``propertyNames`` is not refused: a mapping key is itself validated by a
        # schema, so it decodes to the key side of the mapping (see
        # ``_from_property_names``).
        #
        # ``dependentRequired`` is not refused either: an all-or-none group
        # decodes to ``Inclusive`` keys, any other entry to a ``RequiredWith``
        # (see ``_from_dependent_required``).
        "dependentSchemas",
        "dependencies",
        # Draft 2019-09/2020-12 keywords probatio does not evaluate; ignoring one
        # would widen the schema (accept data the author forbade), so fail closed.
        "unevaluatedProperties",
        "unevaluatedItems",
        # Dynamic references are restrictive (they point at a constraint), so they
        # fail closed too. Their anchors are declarations, not constraints: with
        # every dynamic reference refused, a leftover anchor only names its
        # subschema for a plain ``$ref``, so anchors are not refused.
        "$dynamicRef",
        "$recursiveRef",
    },
)


def _reject_unsupported(node: dict[str, Any]) -> None:
    """Refuse a node carrying a restrictive keyword probatio cannot honor."""
    unsupported = _UNSUPPORTED_KEYWORDS & node.keys()
    if unsupported:
        names = ", ".join(sorted(unsupported))
        message = (
            f"JSON Schema keyword(s) not supported; refusing to silently ignore a "
            f"constraint: {names}"
        )
        raise SchemaError(message)


def _needs_json_equality(value: Any, keyword: str, depth: int = 1) -> bool:
    """Whether Python ``==`` could conflate the value with a boolean or number.

    Only booleans and numbers (anywhere in the value) are ambiguous; strings,
    null, and containers of them compare identically under both models, so those
    keep the plain validators and their round-trip shape.

    The value is document data under ``keyword``, nested as deep as the document
    likes, so the walk is iterative and refuses data nested deeper than a schema
    may be: the checks built from it compare and print it recursively. For the
    same reason it refuses a value whose shared containers expand past
    ``_SHARED_LITERAL_SIZE_LIMIT``.

    ``depth`` is the level the value itself counts as. An ``enum`` array passes
    zero, so its options get the depth a ``const`` value does.
    """
    if isinstance(value, bool | int | float):
        return True
    if not isinstance(value, list | dict):
        return False

    # Only containers wait on the stack, so a wide, flat value costs no more
    # than the walk over its members. A document built in Python (or loaded
    # from YAML with anchors) can hold one container in many places; it is
    # walked again only when reached deeper than before, so sharing cannot
    # multiply the work and no path past the limit is missed.
    needs = False
    shares = False
    deepest: dict[int, int] = {}
    pending: list[tuple[Any, int]] = [(value, depth)]
    while pending:
        container, depth = pending.pop()
        seen_at = deepest.get(id(container))
        if seen_at is not None:
            shares = True
            if seen_at >= depth:
                continue

        deepest[id(container)] = depth

        if depth > _MAX_SCHEMA_DEPTH:
            message = (
                f"JSON Schema '{keyword}' value nests deeper than "
                f"{_MAX_SCHEMA_DEPTH} levels; refusing to decode it"
            )
            raise SchemaError(message)

        members = container.values() if isinstance(container, dict) else container
        for member in members:
            if isinstance(member, bool | int | float):
                needs = True
            elif isinstance(member, list | dict):
                pending.append((member, depth + 1))

    if shares:
        limit = _SHARED_LITERAL_SIZE_LIMIT
        if _json_size(value, limit) > limit:
            message = (
                f"JSON Schema '{keyword}' value holds the same container in "
                f"several places and expands past {limit} values; refusing to "
                "decode it"
            )
            raise SchemaError(message)

    return needs


def _from_const(value: Any) -> Any:
    """Build a const equality check.

    A scalar is returned as a literal (a ``Schema`` validates a literal by
    equality). A list or dict literal would instead be read as a structural
    sub-schema, so it is wrapped in ``Equal`` to keep const's equality semantics.
    A value carrying a number or boolean anywhere gets the JSON-strict check,
    since Python equality would conflate ``1`` with ``True``. Null is the same
    ``NoneType`` check that ``{"type": "null"}`` decodes to: the bare ``None``
    schema is also the "no facet" sentinel, so returned here it would read as an
    absent subschema (``additionalProperties: {"const": null}`` closed the object).
    """
    if _needs_json_equality(value, "const"):
        return _JsonConst(value)
    if isinstance(value, list | dict):
        return Equal(value)
    if value is None:
        return type(None)
    return value


def _from_enum(values: Any) -> Any:
    """Build a membership check from a JSON Schema ``enum``, rejecting a non-array.

    An enum carrying a number or boolean anywhere gets the JSON-strict check
    (``In`` uses Python ``==``, which would conflate ``1`` with ``True``); a
    purely string/null enum keeps ``In`` and its friendlier miss suggestions.
    """
    if not isinstance(values, list):
        message = f"JSON Schema 'enum' must be an array, got {type(values).__name__}"
        raise SchemaError(message)
    # The array is walked as one value, so a container shared between options
    # is walked once and counts toward one expanded size. It starts a level up,
    # which gives each option the depth a ``const`` value gets.
    if _needs_json_equality(values, "enum", depth=0):
        return _JsonEnum(list(values))
    return In(list(values))


def _from_combinator(
    subschemas: Any,
    keyword: str,
    factory: Any,
    ctx: _Decode,
) -> Any:
    """Build an Any/All from ``anyOf``/``allOf``, rejecting a non-array."""
    if not isinstance(subschemas, list):
        message = (
            f"JSON Schema {keyword!r} must be an array, got {type(subschemas).__name__}"
        )
        raise SchemaError(message)
    return factory(*[_from_node(sub, ctx, open_objects=True) for sub in subschemas])


def _from_oneof(subschemas: Any, ctx: _Decode) -> Any:
    """Decode ``oneOf`` with its exact "one and only one branch matches" semantics.

    ``SomeOf`` with ``min_valid == max_valid == 1`` is exactly that: a value
    matching zero or two-or-more branches is rejected, unlike the looser ``anyOf``.
    This keeps an untrusted ``oneOf`` from widening into "any branch matches".
    """
    if not isinstance(subschemas, list):
        message = (
            f"JSON Schema 'oneOf' must be an array, got {type(subschemas).__name__}"
        )
        raise SchemaError(message)
    branches = [_from_node(sub, ctx, open_objects=True) for sub in subschemas]
    return SomeOf(branches, min_valid=1, max_valid=1)


def _from_ref(ref: str, ctx: _Decode) -> Any:
    """Resolve a ``$ref`` JSON pointer to a (memoized) validator for its target.

    The placeholder is cached before the target is built, so a recursive
    reference resolves to the same deferred validator and ties the knot on the
    referenced node rather than the document root.
    """
    target = _ref_target(ref, ctx)

    key = (ref, ctx.open_objects, ctx.fill_defaults)
    existing = ctx.refs.get(key)
    if existing is not None:
        return existing

    deferred = _DeferredRef(ref)
    ctx.refs[key] = deferred
    deferred.schema = Schema(_from_node(target, ctx))

    return deferred


def _ref_target(ref: Any, ctx: _Decode) -> Any:
    """Find the node a ``$ref`` points at, raising ``SchemaError`` when it cannot."""
    if not isinstance(ref, str):
        message = f"JSON Schema '$ref' must be a string, got {type(ref).__name__}"
        raise SchemaError(message)

    try:
        return ctx.targets[ref]
    except KeyError:
        target = ctx.targets[ref] = _resolve_pointer(ref, ctx)
        return target


def _resolve_pointer(ref: str, ctx: _Decode) -> Any:
    """Resolve a local reference against the document.

    A JSON pointer (``#``, ``#/a/b``, ``#/a/0``) walks down from the root, and a
    plain name (``#item``) is the subschema declaring that ``$anchor``. A
    ``$ref`` is a URI, so its fragment is percent-decoded first: ``a%20b`` is
    the name ``a b``. The pointer's own escapes (``~1`` for ``/``, ``~0`` for
    ``~``) come after that, per segment.
    """
    if not ref.startswith("#"):
        message = f"only local JSON pointers are supported, got {ref!r}"
        raise SchemaError(message)

    fragment = unquote(ref[1:])
    if not fragment:
        # A bare ``#`` is the whole document, the common way a recursive schema
        # references its own root, so there is nothing to traverse.
        return ctx.root

    if not fragment.startswith("/"):
        return _anchor_target(fragment, ref, ctx)

    tokens = [
        raw.replace("~1", "/").replace("~0", "~") for raw in fragment[1:].split("/")
    ]
    target: Any = ctx.root
    if ctx.components is not None and tokens[0] == "components":
        target = _components_base(tokens, ref, ctx.components)

    for token in tokens:
        try:
            # A list segment is addressed by an integer index (RFC 6901).
            target = target[int(token)] if isinstance(target, list) else target[token]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            message = f"cannot resolve JSON pointer {ref!r}"
            if ctx.openapi and tokens[0] == "components":
                message += (
                    "; the given components have no such schema"
                    if ctx.components is not None
                    else "; pass the Components Object it points into as components="
                )
            raise SchemaError(message) from exc

    return target


def _components_base(tokens: list[str], ref: str, components: dict[str, Any]) -> Any:
    """Return what a ``#/components/...`` pointer walks down from.

    The pointer is written against the OpenAPI document, which holds the
    components under ``components``, so it walks from a document holding
    nothing else. Only ``schemas`` holds schemas: a pointer into
    ``parameters``, say, would decode an object that is no schema as one.
    """
    if len(tokens) < 3 or tokens[1] != "schemas":
        message = (
            f"JSON Schema '$ref' {ref!r} points into the components but not at "
            "one of components['schemas']"
        )
        raise SchemaError(message)

    return {"components": components}


def _anchor_target(name: str, ref: str, ctx: _Decode) -> Any:
    """Find the one subschema of the document that declares ``$anchor: name``.

    An anchor names a subschema within its resource, and a nested ``$id`` starts
    a resource of its own, with anchors of its own. The decoder reads one
    resource, the document, so an anchor under a nested ``$id`` is refused,
    and so is a name that is missing or declared twice: picking one would be
    guessing at what the reference means.

    A reference made from under a nested ``$id`` names an anchor of that
    resource, not of the document, so it is refused as well. Resolved targets
    are cached by the reference text, which is the same string from either
    resource, so the name is refused wherever it is referenced from.
    """
    if ctx.anchors is None:
        ctx.anchors, ctx.nested_anchor_refs = _anchor_index(ctx.root)
        if ctx.components is not None:
            # A component is no resource of the schema's, but one with an
            # ``$id`` starts a resource of its own all the same, and a
            # reference made under it means an anchor of that resource. Its
            # anchors stay out of the index: the schema's own are what a plain
            # name resolves to. Only the components the schema reaches count,
            # since the rest are never read, and they are all found here, up
            # front: a target is cached by its reference text, so one resolved
            # before its component was looked at would slip past the check.
            reached = _reached_components(ctx.root, ctx.components)
            _, nested_refs = _anchor_index({"components": {"schemas": reached}})
            ctx.nested_anchor_refs |= nested_refs

    if name in ctx.nested_anchor_refs:
        message = (
            f"JSON Schema '$ref' {ref!r} is made from under a nested '$id', "
            f"which resolves it against a resource of its own; not supported"
        )
        raise SchemaError(message)

    declarations = ctx.anchors.get(name, [])
    if not declarations:
        message = f"JSON Schema '$ref' {ref!r} names no '$anchor' in the document"
        raise SchemaError(message)

    if len(declarations) > 1:
        message = (
            f"JSON Schema '$anchor' {name!r} is declared more than once, so "
            f"{ref!r} is ambiguous"
        )
        raise SchemaError(message)

    target, embedded = declarations[0]
    if embedded:
        message = (
            f"JSON Schema '$anchor' {name!r} sits under a nested '$id', which "
            f"starts a resource of its own; {ref!r} is not supported"
        )
        raise SchemaError(message)

    return target


# Keywords whose value is data, not a schema, so an ``$anchor`` inside one
# declares nothing.
_DATA_KEYWORDS = frozenset({"const", "enum", "default", "examples", "example"})

# Keywords whose value maps names to subschemas. The names are property or
# definition names, not keywords: a property called ``default`` or ``$id`` is a
# schema like any other, so the walk steps straight to the subschemas.
_SCHEMA_MAP_KEYWORDS = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
)


def _anchor_index(
    root: Any,
) -> tuple[dict[str, list[tuple[Any, bool]]], frozenset[str]]:
    """Map each ``$anchor`` (or ``$dynamicAnchor``) name to the subschemas declaring it.

    Also returns the anchor names a ``$ref`` under a nested ``$id`` points at.

    Each declaration carries whether it sits under a nested ``$id`` (the root's
    own ``$id`` names the document, and changes nothing). Any nested one counts,
    a fragment-only ``#foo`` included: validators disagree on whether that
    starts a resource, so the decoder does not pick a side. The walk is
    iterative, so a deep document cannot exhaust the stack, and visits each
    container at most twice: once in the document's own resource and once under
    a nested ``$id``. A Python document can share one dict between both places,
    and the visit inside the nested resource must not be skipped because the
    other one came first.

    A keyword the decoder does not know (a vendor ``x-`` extension, say) is
    walked like any other: the specification leaves open whether a subschema
    inside one can be referenced, and tools do keep schemas there. So an anchor
    in one counts, and when it repeats a name declared elsewhere the reference
    is refused as ambiguous. Resolving it to either side would be guessing, and
    skipping such keywords would stop their anchors resolving at all.
    """
    index: dict[str, list[tuple[Any, bool]]] = {}
    nested_refs: set[str] = set()
    seen: set[tuple[int, bool]] = set()
    pending: list[tuple[Any, bool]] = [(root, False)]
    while pending:
        node, embedded = pending.pop()
        if not isinstance(node, dict | list) or (id(node), embedded) in seen:
            continue

        seen.add((id(node), embedded))
        if isinstance(node, list):
            pending.extend((item, embedded) for item in node)
            continue

        if node is not root and "$id" in node:
            embedded = True

        # A ``$dynamicAnchor`` is a plain name too, for an ordinary ``$ref``. One
        # node naming itself twice the same way still declares it once.
        names = [node.get("$anchor"), node.get("$dynamicAnchor")]
        for name in dict.fromkeys(name for name in names if isinstance(name, str)):
            index.setdefault(name, []).append((node, embedded))

        ref = node.get("$ref")
        if embedded and isinstance(ref, str) and _names_an_anchor(ref):
            nested_refs.add(unquote(ref[1:]))

        for keyword, child in node.items():
            pending.extend(
                (walked, embedded) for walked in _anchor_walk(keyword, child)
            )

    return index, frozenset(nested_refs)


def _anchor_walk(keyword: str, child: Any) -> list[Any]:
    """Return what the anchor walk visits next under one keyword of a schema.

    A data keyword holds no schema. A keyword mapping names to subschemas hands
    over the subschemas themselves, so a name that spells a keyword is not read
    as one. Anything else is walked as it is.
    """
    if keyword in _DATA_KEYWORDS:
        return []

    if keyword in _SCHEMA_MAP_KEYWORDS and isinstance(child, dict):
        return list(child.values())

    if keyword == "components" and isinstance(child, dict):
        # OpenAPI keeps its named schemas one level down, under
        # ``components.schemas``: those names are not keywords either.
        walked: list[Any] = []
        for section, members in child.items():
            if section == "schemas" and isinstance(members, dict):
                walked.extend(members.values())
            else:
                walked.append(members)
        return walked

    return [child]


def _reached_components(root: Any, components: dict[str, Any]) -> dict[str, Any]:
    """Return the components the schema refers to, directly or through others.

    It follows each ``#/components/schemas/<name>`` reference the way the
    decoder reads one (percent-decoded, then the pointer's own escapes), from
    the schema and from every component reached so far. A pointer deeper into
    a component reaches all of it. The walk is iterative and visits each
    container once, so a deep or cyclic document cannot exhaust the stack.
    """
    # ``from_openapi`` has checked the shape already: ``schemas``, when there,
    # is a dict.
    schemas = components.get("schemas", {})
    reached: dict[str, Any] = {}
    seen: set[int] = set()
    pending: list[Any] = [root]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict | list) or id(node) in seen:
            continue

        seen.add(id(node))
        if isinstance(node, list):
            pending.extend(node)
            continue

        name = _component_name(node.get("$ref"))
        if name is not None and name in schemas and name not in reached:
            reached[name] = schemas[name]
            pending.append(schemas[name])

        for keyword, child in node.items():
            pending.extend(_anchor_walk(keyword, child))

    return reached


def _component_name(ref: Any) -> str | None:
    """Return the component a ``#/components/schemas/...`` reference names."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None

    tokens = [
        raw.replace("~1", "/").replace("~0", "~") for raw in unquote(ref[1:]).split("/")
    ]
    if len(tokens) < 4 or tokens[:3] != ["", "components", "schemas"]:
        return None

    return tokens[3]


def _names_an_anchor(ref: str) -> bool:
    """Whether a ``$ref`` is a plain-name fragment (``#item``), not a pointer."""
    return ref.startswith("#") and not unquote(ref[1:]).startswith("/") and ref != "#"


def _from_typed(node: dict[str, Any], ctx: _Decode) -> Any:
    """Dispatch on the ``type`` keyword, one of the seven JSON Schema type names.

    Only reached when ``type`` is present (a typeless node is handled by its
    constraints upstream), so the keyword must be a string or an array of them.
    """
    json_type = node.get("type")
    if isinstance(json_type, list):
        return _from_type_list(node, json_type, ctx)

    # A non-string, non-array ``type`` (including an explicit ``null``) is malformed.
    # Reject it rather than letting it leak as a hashing or membership error, or fall
    # through and widen to an accept-anything schema.
    if not isinstance(json_type, str):
        message = (
            f"JSON Schema 'type' must be a string or array, "
            f"got {type(json_type).__name__}"
        )
        raise SchemaError(message)

    if json_type in _SIMPLE_TYPES:
        return _SIMPLE_TYPES[json_type]

    if json_type == "object":
        return _from_object(node, ctx)

    if json_type == "array":
        return _from_array(node, ctx)

    if json_type == "string":
        return _from_string(node)

    if json_type in ("integer", "number"):
        base = _JSON_INTEGER if json_type == "integer" else _JSON_NUMBER
        return _from_number(node, base=base)

    # A non-empty ``type`` that is none of the seven JSON Schema types is malformed.
    # The schema may be untrusted, so it fails closed here rather than ignoring the
    # type and widening to an accept-anything ``object`` that would swallow the
    # sibling constraint keywords and accept input the author meant to forbid.
    message = f"JSON Schema 'type' is not a recognized type name: {json_type!r}"
    raise SchemaError(message)


def _from_type_list(node: dict[str, Any], types: list[Any], ctx: _Decode) -> Any:
    """Render a ``type`` array (``["string", "null"]``) as an Any of each type.

    ``types`` is untrusted JSON, so each entry must be a string: a non-string entry
    (a ``null`` becomes a ``type`` of None, which would otherwise fall through to an
    accept-anything schema and silently widen validation) is refused.
    """
    for name in types:
        if not isinstance(name, str):
            message = (
                f"JSON Schema 'type' array entries must be strings, "
                f"got {type(name).__name__}"
            )
            raise SchemaError(message)

    # Each entry decodes the whole node again, properties and all, so a repeated
    # one would multiply the work by the length of the list. JSON Schema requires
    # the entries to be unique, and a repeat adds nothing to the accept set, so
    # each type decodes once, in the order it first appears.
    validators = [
        None if name == "null" else _from_typed({**node, "type": name}, ctx)
        for name in dict.fromkeys(types)
    ]
    return AnyValidator(*validators)


_NUMERIC_BOUND_KEYS = frozenset(
    {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
)


# Object and array assertion keywords. On a node without a ``type``, these still
# constrain instances of their type (any other instance passes them vacuously),
# so a typeless node carrying one must not decode to an accept-anything schema.
_OBJECT_KEYWORDS = frozenset(
    {
        "properties",
        "required",
        "additionalProperties",
        "propertyNames",
        "minProperties",
        "maxProperties",
        "dependentRequired",
    },
)


_ARRAY_KEYWORDS = frozenset({"items", "prefixItems", "minItems", "maxItems"})


# The Python types a JSON number can arrive as, for scoping the numeric keywords.
# ``bool`` is absent by design; ``_WhenType`` passes booleans through, since
# Python calls one an ``int`` and JSON does not.
_JSON_NUMBER_TYPES = (int, float)


def _combine_constraints(node: dict[str, Any], ctx: _Decode) -> Any:
    """Combine a node's standalone constraint keywords into one validator, or None.

    With no ``type``, a JSON Schema still carries meaning through keywords like
    ``minimum``, ``minLength``, ``multipleOf``, ``uniqueItems``, and ``contains``.
    Each becomes its matching validator so the encoder's typeless output (a bare
    ``Range``, ``Length``, ``MultipleOf``, ``Unique``, or ``ContainsCount``) round
    trips. Object and array assertions (``properties``, ``required``, ``items``,
    and their siblings) also apply without a ``type``, scoped to instances of
    their type. None means the node carries no recognized constraint.
    """
    constraints = _from_constraints(node, ctx)
    if not constraints:
        return None

    if len(constraints) == 1:
        return constraints[0]

    return All(*constraints)


def _from_constraints(node: dict[str, Any], ctx: _Decode) -> list[Any]:
    """Collect the standalone constraint validators present on a node."""
    constraints: list[Any] = []
    has_array = bool(_ARRAY_KEYWORDS & node.keys())
    if _NUMERIC_BOUND_KEYS & node.keys():
        constraints.append(_WhenType(_JSON_NUMBER_TYPES, _from_range(node)))
    if "multipleOf" in node:
        constraints.append(_WhenType(_JSON_NUMBER_TYPES, _from_multiple_of(node)))
    if "minLength" in node or "maxLength" in node:
        constraints.append(
            _WhenType(
                str,
                Length(
                    min=_item_count(node, "minLength"),
                    max=_item_count(node, "maxLength"),
                ),
            ),
        )
    if "pattern" in node:
        constraints.append(_WhenType(str, _JsonPattern(_safe_pattern(node["pattern"]))))
    # When array keywords are present, the array facet below reads uniqueItems
    # and contains itself, scoped to arrays; adding them standalone here too
    # would double-apply them.
    if node.get("uniqueItems") is True and not has_array:
        constraints.append(_JsonUnique())
    if "contains" in node and not has_array:
        constraints.append(_WhenType(list, _from_contains(node, ctx)))
    if _OBJECT_KEYWORDS & node.keys():
        constraints.append(_WhenType(dict, _from_object(node, ctx)))
    if has_array:
        constraints.append(_WhenType(list, _from_array(node, ctx)))

    return constraints


def _from_dependent_required(
    dependent: Any, mapping: dict[Any, Any]
) -> list[RequiredWith]:
    """Decode ``dependentRequired``: ``Inclusive`` groups, and ``RequiredWith`` rules.

    Each entry says "when this name is present, these must be too", which is
    exactly a ``RequiredWith`` with one trigger. A set of optional properties
    that all require each other is all-or-none, though, and that has a marker of
    its own: each such group becomes ``Inclusive`` keys, the form
    ``to_json_schema`` emits for one. Everything else (one name requiring
    another but not the reverse, or a group with a required, secret or
    undeclared member) becomes one ``RequiredWith`` per entry, returned for the
    caller to run on the instance.
    """
    graph = _dependency_graph(dependent)
    optional = {key.schema: key for key in mapping if type(key) is Optional}
    ruled: set[str] = set()

    # An index makes the group id, not the member names joined: a property name
    # may contain any character, so no join separator is collision-free (``a_b``
    # plus ``c`` and ``a`` plus ``b_c`` would both read ``a_b_c`` and merge two
    # unrelated groups). Components are sorted, so the ids are stable.
    index = 0
    for members in _connected_groups(graph):
        # Only a declared optional property can join an ``Inclusive`` group. A
        # name that is required, secret, or undeclared cannot.
        if not _all_or_none(graph, members) or not optional.keys() >= set(members):
            ruled.update(members)
            continue

        group = f"inclusive_{index}"
        index += 1
        for key in (optional[name] for name in members):
            replacement = Inclusive(
                key.schema,
                group,
                msg=key.msg,
                default=key.default,
                description=key.description,
            )
            mapping[replacement] = mapping.pop(key)

    return [
        RequiredWith(name, *required)
        for name, required in graph.items()
        if name in ruled and required
    ]


def _dependency_graph(dependent: Any) -> dict[str, dict[str, None]]:
    """Validate a ``dependentRequired`` map and return it, each name to its own.

    Each name's requirements come back as the keys of a dict: in the order the
    document gives them, once each, and quick to look one up in.

    Raises ``SchemaError`` for any shape the keyword does not allow, and for a
    name that requires itself.
    """
    if not isinstance(dependent, dict):
        message = (
            "JSON Schema 'dependentRequired' must be an object, got "
            f"{type(dependent).__name__}"
        )
        raise SchemaError(message)

    graph: dict[str, dict[str, None]] = {}
    for name, deps in dependent.items():
        if not isinstance(name, str):
            message = "JSON Schema 'dependentRequired' keys must be property names"
            raise SchemaError(message)
        if not (isinstance(deps, list) and all(isinstance(dep, str) for dep in deps)):
            message = (
                f"JSON Schema 'dependentRequired[{name}]' must be an array of "
                "property names"
            )
            raise SchemaError(message)
        if name in deps:
            message = f"JSON Schema 'dependentRequired[{name}]' cannot depend on itself"
            raise SchemaError(message)
        graph[name] = dict.fromkeys(deps)

    return graph


def _all_or_none(graph: dict[str, dict[str, None]], members: list[str]) -> bool:
    """Whether every requirement inside a connected group runs both ways.

    Then any member present forces its neighbours present, and by connectivity
    the whole group: all or none.
    """
    return all(
        name in graph.get(dep, {}) for name in members for dep in graph.get(name, {})
    )


def _connected_groups(graph: dict[str, dict[str, None]]) -> list[list[str]]:
    """Return the connected groups of names the requirements link, two or more each.

    A requirement links two names whichever way it points. A name that requires
    nothing and is required by nothing constrains nothing, so it is left out.
    Each group and the list of groups are sorted, so the caller's group ids are
    stable regardless of the input's key order.
    """
    links: dict[str, set[str]] = {}
    for name, deps in graph.items():
        for dep in deps:
            links.setdefault(name, set()).add(dep)
            links.setdefault(dep, set()).add(name)

    seen: set[str] = set()
    groups: list[list[str]] = []
    for start in links:
        if start in seen:
            continue
        stack = [start]
        component: list[str] = []
        while stack:
            member = stack.pop()
            if member in seen:
                continue
            seen.add(member)
            component.append(member)
            stack.extend(links[member] - seen)
        groups.append(sorted(component))
    return sorted(groups)


def _from_object(node: dict[str, Any], ctx: _Decode) -> Any:
    """Render a JSON Schema object as a mapping schema."""
    properties = node.get("properties", {})
    if not isinstance(properties, dict):
        message = f"JSON Schema 'properties' must be an object, got {type(properties).__name__}"
        raise SchemaError(message)

    required_raw = node.get("required", [])
    if not isinstance(required_raw, list):
        message = f"JSON Schema 'required' must be an array, got {type(required_raw).__name__}"
        raise SchemaError(message)

    # ``required`` entries are property names, so every entry must be a string. A
    # non-string entry (a number, or an unhashable nested array or object) never
    # matches a property name, so it would silently make a required field optional;
    # refuse it rather than honor a malformed document.
    if not all(isinstance(entry, str) for entry in required_raw):
        message = "JSON Schema 'required' must contain only property names (strings)"
        raise SchemaError(message)

    key_validator = _from_property_names(node, ctx)
    allowed = _key_filter(key_validator)

    required: set[Any] = set(required_raw)

    # A required name the key schema rejects has to be present and may never be
    # present, so nothing satisfies the object. Rendering the individual key as
    # forbidden would still accept every object that simply omits it, which is
    # wider than the document allows; refuse the lot instead.
    if not all(map(allowed, required)):
        return In([])

    mapping: dict[Any, Any] = {}
    for name, subschema in properties.items():
        # ``propertyNames`` covers declared names too, so a property its key
        # schema rejects can never legally appear. That is what ``Forbidden``
        # says, and it is already how a ``properties`` entry of ``false`` renders.
        if subschema is False or not allowed(name):
            mapping[Forbidden(name)] = object
            continue
        value_schema = _from_node(subschema, ctx)
        key = _from_key(
            name,
            subschema,
            value_schema,
            ctx,
            required=name in required,
        )
        mapping[key] = value_schema

    additional = node.get("additionalProperties")
    additional_schema = (
        _from_node(additional, ctx) if isinstance(additional, dict) else None
    )

    # An undeclared name is an additional property, so ``additionalProperties:
    # false`` forbids it while ``required`` demands it: nothing satisfies the
    # object. Treating the name as declared would accept the very objects the
    # document rules out.
    if additional is False and required - properties.keys():
        return In([])

    # A ``required`` name with no ``properties`` entry is still a presence
    # constraint; dropping it would widen an untrusted schema. Its value schema
    # is whatever ``additionalProperties`` says (an undeclared property), or
    # anything.
    for name in sorted(required - properties.keys()):
        mapping[Required(name)] = (
            additional_schema if additional_schema is not None else object
        )

    # An undeclared key is validated by the mapping's variable key. Without
    # ``propertyNames`` that is plain ``str`` (every JSON key); with it, the
    # decoded key schema, so the constraint reaches the keys it was written for.
    if additional_schema is not None:
        mapping[str if key_validator is _NO_KEY_SCHEMA else key_validator] = (
            additional_schema
        )
    elif key_validator is not _NO_KEY_SCHEMA and additional is not False:
        # Names constrained, values not: undeclared keys stay allowed, but each
        # one still has to satisfy the key schema.
        mapping[key_validator] = object

    rules = (
        _from_dependent_required(node["dependentRequired"], mapping)
        if "dependentRequired" in node
        else []
    )

    open_object = _base_reads_open(
        node,
        mapping,
        ctx,
        closes_by_default=(
            "properties" in node
            and additional is None
            and key_validator is _NO_KEY_SCHEMA
        ),
    )
    base = _object_base(
        mapping,
        additional,
        declared="properties" in node,
        constrained_keys=key_validator is not _NO_KEY_SCHEMA,
        open_object=open_object,
    )
    # Counted and checked first, on the instance itself: after the base, a
    # filled-in default would count as a property the instance never had.
    checks: list[Any] = []
    min_props = _item_count(node, "minProperties")
    max_props = _item_count(node, "maxProperties")
    if min_props is not None or max_props is not None:
        checks.append(Length(min=min_props, max=max_props))
    checks.extend(rules)
    if checks:
        return All(*checks, base)

    return base


# "This node carries no key constraint", distinct from every value a key schema
# can decode to. ``None`` cannot serve: ``{"const": null}`` decodes to it and is a
# real constraint (no JSON key is null), so sharing the sentinel would drop it.
_NO_KEY_SCHEMA = object()


def _from_property_names(node: dict[str, Any], ctx: _Decode) -> Any:
    """Decode ``propertyNames`` into a key validator, or ``_NO_KEY_SCHEMA``.

    A mapping key is itself validated by a schema, so ``propertyNames`` maps onto
    the key side of the mapping directly. A key schema that accepts anything
    (``{}`` or ``true``) constrains nothing, so it reports ``_NO_KEY_SCHEMA`` and
    the object keeps whatever shape ``additionalProperties`` alone would give it.

    Plain ``{"type": "string"}`` is *not* folded away, even though every JSON key
    is a string: the decoded schema also runs against Python mappings, where a
    non-string key is reachable. It costs nothing anyway, since ``str`` is the key
    the mapping would use regardless.
    """
    if "propertyNames" not in node:
        return _NO_KEY_SCHEMA

    key_validator = _from_node(node["propertyNames"], ctx)
    if key_validator is object:
        return _NO_KEY_SCHEMA

    # The key validator goes in as a dict key, so an unhashable decode (a nested
    # mapping schema) cannot be installed at all. Refuse it rather than let the
    # dict write raise, and rather than drop the constraint.
    try:
        hash(key_validator)
    except TypeError:
        message = (
            "JSON Schema 'propertyNames' does not decode to a usable key "
            "validator; refusing to silently ignore the constraint"
        )
        raise SchemaError(message) from None

    # A key schema that decodes to a plain value (``{"const": "a"}`` or
    # ``{"type": "null"}``) would go in as a *literal* key, and a marker compares
    # equal to its own name (``Optional("a") == "a"``, same hash), so it would
    # silently replace a declared property rather than constrain the key. Wrapping
    # it keeps it a key *validator*, which the engine matches separately.
    if not callable(key_validator):
        return Equal(key_validator)

    return key_validator


def _key_filter(key_validator: Any) -> Callable[[str], bool]:
    """Build the "may this property name appear" test for a decoded key schema.

    The key schema is compiled once here rather than per name, and a name it
    rejects is reported as not allowed. Only ``Invalid`` counts as a rejection;
    any other failure is a malformed schema and belongs to ``_decode``.

    A key schema that refers to the schema still being built (``{"$ref": "#"}``)
    is the one case this cannot answer: running it would re-enter a reference
    whose target does not exist yet. Guessing would either forbid a property the
    document allows or accept one it forbids, so the document is refused instead.
    """
    if key_validator is _NO_KEY_SCHEMA:
        return lambda _name: True

    compiled = Schema(key_validator)

    def allowed(name: str) -> bool:
        try:
            compiled(name)
        except Invalid:
            return False
        except RuntimeError as exc:
            message = (
                "JSON Schema 'propertyNames' refers to the schema being built, so "
                "it cannot be resolved against a declared property name; refusing "
                "rather than guessing at the constraint"
            )
            raise SchemaError(message) from exc
        return True

    return allowed


def _object_base(
    mapping: dict[Any, Any],
    additional: Any,
    *,
    declared: bool,
    constrained_keys: bool,
    open_object: bool,
) -> Any:
    """Pick the base object schema from the property map and additionalProperties.

    A declared property set is a closed contract (probatio's deliberate strict
    default), except where ``open_object`` says it reads open: inside a
    combinator, or beside branches that admit names nobody listed. And
    ``{"type": "object"}`` with no declared properties and no explicit
    ``additionalProperties`` is "any object", not a closed empty one; an explicit
    ``additionalProperties: false`` keeps an empty object closed. A ``required``
    list without a ``properties`` set constrains presence only, so undeclared
    extra keys stay allowed.

    A ``propertyNames`` key schema is the exception to all of that: it constrains
    every key, so the object can never render open. ``ALLOW_EXTRA`` would wave
    through precisely the keys the key schema exists to reject.

    A closed object is a ``Schema`` of its own, never a bare mapping. A bare
    mapping inherits the ``extra`` of the schema around it, so inside an open
    parent (``additionalProperties: true``, or anywhere under a combinator) an
    explicit ``additionalProperties: false`` would quietly accept extra keys.
    """
    if constrained_keys:
        return Schema(mapping, extra=PREVENT_EXTRA)

    if additional is True:
        return Schema(mapping, extra=ALLOW_EXTRA)

    if additional is None and (open_object or not declared):
        return Schema(mapping, extra=ALLOW_EXTRA) if mapping else dict

    return Schema(mapping, extra=PREVENT_EXTRA)


def _base_reads_open(
    node: dict[str, Any],
    mapping: dict[Any, Any],
    ctx: _Decode,
    *,
    closes_by_default: bool,
) -> bool:
    """Whether an object reads open; a closed one admits its branch names first.

    ``closes_by_default`` is a declared property set with no
    ``additionalProperties`` and no ``propertyNames``, the shape the strict
    default closes. Inside a combinator every object reads open. Outside one, a
    closed object takes in the names its combinator branches declare (see
    ``_branch_names``), or reads open when a branch admits names it does not list.
    """
    if ctx.open_objects:
        return True

    if not closes_by_default:
        return False

    branch_names = _branch_names(node, ctx)
    if branch_names is None:
        return True

    # The object is open in the spec, so admitting a name only takes back part of
    # the strict default's narrowing, never more. Its value is left to the branch
    # that declares it.
    declared = node["properties"].keys() | set(node.get("required", []))
    for name in sorted(branch_names - declared):
        mapping[Optional(name)] = object

    return False


def _admits_unlisted_names(branch: dict[str, Any]) -> bool:
    """Whether a branch lets through property names it does not list.

    ``additionalProperties: true`` or a schema does. So does ``propertyNames``,
    except beside ``additionalProperties: false``: there it only filters names
    the branch already lists, and admits nothing new.
    """
    additional = branch.get("additionalProperties")
    if additional is True or isinstance(additional, dict):
        return True

    return "propertyNames" in branch and additional is not False


# The combinators whose branches a value must (or may) match, so a name one of
# them declares is a name the value may carry. ``not`` is absent on purpose: a
# name it declares is one the value must *not* match on.
_BRANCH_KEYWORDS = ("allOf", "anyOf", "oneOf")


def _branch_names(node: dict[str, Any], ctx: _Decode) -> frozenset[str] | None:
    """Collect the property names a closed base's combinator branches declare.

    ``{"properties": {"bar": ...}, "allOf": [{"properties": {"foo": ...}}]}``
    expects ``foo`` and ``bar`` together. Closed against ``foo``, the base would
    reject every value the ``allOf`` exists to describe. So the base admits each
    name its ``allOf``, ``anyOf`` and ``oneOf`` branches list in ``properties`` or
    ``required``, following their own nested combinators and references, and
    stays closed against everything else.

    None means a branch admits names nobody listed: ``additionalProperties: true``
    or a schema, or a ``propertyNames`` pattern without ``additionalProperties:
    false`` (see ``_admits_unlisted_names``). That is a branch saying extra
    names are expected, so the base reads open. The base is open in the spec, so
    that is never wider than the document; closing it would reject exactly the
    names the branch was written for. None also means the decode ran out of
    ``_BRANCH_NAME_BUDGET``; open is the spec's reading, so that is safe too.

    Every branch and reference reached here was decoded before the base (the
    combinator facets come first), so each is already known to be well formed.
    """
    names: set[str] = set()
    followed: set[str] = set()
    pending: list[Any] = []

    def queue(branches: list[Any]) -> bool:
        """Queue branches, paid for before they are copied; False once spent.

        Paying at the queue rather than at the pop means a walk that returns early
        has still paid for every list it copied, once for each object sharing it.
        """
        ctx.branch_budget -= len(branches)
        if ctx.branch_budget < 0:
            return False

        pending.extend(branches)
        return True

    def queue_branches_of(schema: dict[str, Any]) -> bool:
        """Queue the ``allOf``, ``anyOf`` and ``oneOf`` branches of one schema."""
        return all(queue(schema.get(keyword, [])) for keyword in _BRANCH_KEYWORDS)

    # Without branches there is nothing to admit and nothing to spend. Asking the
    # budget anyway would open every plain closed object once an earlier one used
    # it up.
    if not any(node.get(keyword) for keyword in _BRANCH_KEYWORDS):
        return frozenset()
    if not queue_branches_of(node):
        return None

    while pending:
        branch = pending.pop()
        if not isinstance(branch, dict):
            continue

        if _admits_unlisted_names(branch):
            return None

        # A branch under a non-object ``type`` may carry these keywords unchecked,
        # so their shape is not guaranteed; a name from one is still harmless.
        properties = branch.get("properties")
        if not isinstance(properties, dict):
            properties = {}
        required = branch.get("required")
        if not isinstance(required, list):
            required = []

        # Charged per entry before the scan, not per distinct name after it: a
        # ``required`` list may repeat one name a million times, and every
        # object sharing that branch would scan it in full. The distinct names
        # are never more than the entries, so this also bounds the mapping they
        # become.
        ctx.branch_budget -= len(properties) + len(required)
        if ctx.branch_budget < 0:
            return None

        names.update(properties)
        names.update(entry for entry in required if isinstance(entry, str))

        ref = branch.get("$ref")
        if isinstance(ref, str) and ref not in followed:
            followed.add(ref)
            if not queue([_ref_target(ref, ctx)]):
                return None

        if not queue_branches_of(branch):
            return None

    return frozenset(names)


def _from_key(
    name: str,
    subschema: Any,
    value_schema: Any,
    ctx: _Decode,
    *,
    required: bool,
) -> Marker:
    """Build the Required/Optional marker for one object property.

    A ``writeOnly`` property is a secret, so the key is wrapped in ``Secret`` (its
    value is redacted from error output), the counterpart of the ``writeOnly`` that
    ``to_json_schema`` emits for a ``Secret`` key.

    JSON Schema ``default`` is an annotation: it never satisfies ``required``. A
    probatio ``Required`` marker with a default does (it fills the value in), so a
    required property keeps presence enforcement and drops the default. On an
    optional property the default only fills the output, leaving the accept set
    unchanged, so there it is applied, provided the property's own schema accepts
    it. The engine validates a filled-in default like any other value, so one the
    schema rejects would turn an absent key into an invalid one.

    Inside a combinator, and in a ``$ref`` beside a keyword that validates, the
    default is dropped (see ``_defaults_left_out``). There the output does not
    stay output: it feeds the next branch or facet, and a filled-in default
    would satisfy a ``required`` the instance never met.
    """
    marker_cls = Required if required else Optional
    description = subschema.get("description") if isinstance(subschema, dict) else None
    if (
        not required
        and ctx.fill_defaults
        and isinstance(subschema, dict)
        and "default" in subschema
        and _cheap_to_check(subschema, ctx)
        and _accepts(value_schema, subschema["default"])
    ):
        marker: Marker = marker_cls(
            name,
            default=subschema["default"],
            description=description,
        )
    else:
        marker = marker_cls(name, description=description)

    if isinstance(subschema, dict) and subschema.get("writeOnly") is True:
        return Secret(marker)
    return marker


# How many schema nodes a property may spread out to, references followed, for
# its default to be checked while decoding.
_DEFAULT_CHECK_BUDGET = 10_000


# How large a default may be to be checked, counting its containers, their
# members and the characters of its strings. A ``pattern`` can take time
# quadratic in the string it is matched against.
_DEFAULT_SIZE_LIMIT = 256


# The schema budget shrinks as the default grows: the two multiply.
_DEFAULT_CHECK_WORK = 100_000


def _cheap_to_check(subschema: dict[str, Any], ctx: _Decode) -> bool:
    """Whether validating against a property's schema is bounded work.

    Checking a default runs the decoded validator once, while decoding. A
    document can make that expensive without being large: a ``$ref`` chain in
    which each definition names the one before it twice doubles the work per
    level. So the schema is walked the way validation walks it, following every
    reference each time it appears, and the check is skipped past a fixed number
    of nodes. A default that is not checked is not carried, which costs the
    fill-in and never rejects an input.

    The default counts too. Every node may look at all of it, and a ``pattern``
    takes up to quadratic time in a string, so a large default is not checked at
    all and a larger one leaves a smaller budget for the schema.
    """
    size = _json_size(subschema["default"], _DEFAULT_SIZE_LIMIT)
    if size > _DEFAULT_SIZE_LIMIT:
        return False

    budget = min(_DEFAULT_CHECK_BUDGET, _DEFAULT_CHECK_WORK // size)
    pending: list[Any] = [subschema]
    # Each pointer is resolved once: splitting a long one again for every
    # appearance would be work the budget does not see. ``None`` marks one that
    # does not resolve.
    targets: dict[str, Any] = {}
    spent = 0
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            children: list[Any] = node
        elif isinstance(node, dict):
            children = list(node.values())
            ref = node.get("$ref")
            if isinstance(ref, str):
                children.append(_reference_target(ref, ctx, targets))
        else:
            continue

        # Charged before the children are queued, so a wide node reached through
        # many references cannot grow the queue past the budget either.
        spent += 1 + len(children)
        if spent > budget:
            return False

        pending.extend(children)

    return True


def _json_size(value: Any, limit: int) -> int:
    """Measure a JSON value, stopping once it is known to be past ``limit``.

    A scalar counts one, a string its characters, a container itself plus what
    it holds (keys included). Never less than one.

    Whatever waits to be measured counts at least one, so a container whose
    members no longer fit under the limit ends the walk without being queued:
    the work list never grows past the limit either.
    """
    pending: list[Any] = [value]
    size = 0
    while pending and size <= limit:
        item = pending.pop()
        if isinstance(item, str):
            size += max(len(item), 1)
            continue

        size += 1
        if not isinstance(item, list | dict):
            continue

        waiting = len(item) * 2 if isinstance(item, dict) else len(item)
        if size + len(pending) + waiting > limit:
            return limit + 1

        if isinstance(item, dict):
            for key, member in item.items():
                pending.extend((key, member))
        else:
            pending.extend(item)

    return size


def _reference_target(ref: str, ctx: _Decode, targets: dict[str, Any]) -> Any:
    """Resolve a pointer for the budget walk, remembering the answer.

    The walk does not tell a schema from literal data, and counting data as schema
    only overstates the work. Data may hold a ``$ref`` key that points nowhere,
    though. A reference in a schema position resolved when the property was
    decoded, so a pointer that fails here is such data: it resolves to ``None``,
    which the walk passes over.
    """
    if ref not in targets:
        try:
            targets[ref] = _resolve_pointer(ref, ctx)
        except SchemaError:
            targets[ref] = None

    return targets[ref]


def _accepts(validator: Any, value: Any) -> bool:
    """Whether a decoded validator accepts a value from the document.

    The validator is one this module just built, so running it is not running
    user code. A recursive ``$ref`` that is still being built cannot answer yet;
    that counts as not accepted, which only costs the fill-in of a default and
    never rejects an input.
    """
    try:
        Schema(validator)(value)
    except (Invalid, RuntimeError):
        return False

    return True


def _from_prefix_items(prefix: Any, node: dict[str, Any], ctx: _Decode) -> Any:
    """Decode a positional ``prefixItems`` array, closed or with a tail.

    ``prefixItems`` only describes the positions that are present: a shorter
    array is valid, and ``minItems`` is what makes positions mandatory. What
    follows the positions is up to ``items``: ``false`` forbids any item past
    them (the closed form ``to_json_schema`` emits for an ``ExactSequence``), a
    schema checks each of them, and without one they may be anything.

    So a closed array may have any length that ``minItems``, ``maxItems`` and the
    number of positions allow. When they pin the length to the full prefix (the
    form ``to_json_schema`` emits) that is an ``ExactSequence``; otherwise one
    ``_JsonPrefixItems`` carries the range, which is empty (no array is valid)
    when ``minItems`` lies beyond the positions or above ``maxItems``. An open
    array is one ``_JsonPrefixItems`` with the tail, bounded only by
    ``minItems`` and ``maxItems``.
    """
    if not isinstance(prefix, list):
        message = (
            f"JSON Schema 'prefixItems' must be an array, got {type(prefix).__name__}"
        )
        raise SchemaError(message)

    positions = [_from_node(element, ctx) for element in prefix]
    tail = _prefix_tail(node, ctx)
    min_items = _item_count(node, "minItems")
    max_items = _item_count(node, "maxItems")
    shortest = 0 if min_items is None else min_items

    if tail is not None:
        return _JsonPrefixItems(positions, shortest, max_items, tail)

    longest = len(positions) if max_items is None else min(max_items, len(positions))
    if shortest == longest == len(positions):
        return ExactSequence(positions)

    return _JsonPrefixItems(positions, shortest, longest)


def _prefix_tail(node: dict[str, Any], ctx: _Decode) -> Any:
    """Decode what ``items`` says past the ``prefixItems``, or None when it is ``false``."""
    items = node.get("items", True)
    if items is False:
        return None

    if items is not True and not isinstance(items, dict):
        # The Draft-4 positional form is a list; beside ``prefixItems`` it is
        # as unsupported as anywhere else.
        message = (
            "JSON Schema array 'items' must be an object; the positional list "
            "form is not supported (use 'prefixItems')"
        )
        raise SchemaError(message)

    return _from_node(items, ctx)


def _from_array(node: dict[str, Any], ctx: _Decode) -> Any:
    """Render a JSON Schema array as a sequence schema, honoring item-count bounds.

    ``prefixItems`` with ``items: false`` (a closed, fixed-length positional array)
    round-trips an ``ExactSequence``; with a tail it reads as a
    ``_JsonPrefixItems`` (see ``_from_prefix_items``). Without ``prefixItems``,
    ``items: false`` forbids every element (only the empty array validates) and
    ``items: true`` carries no per-item schema, so it reads as an unconstrained
    list.
    """
    prefix = node.get("prefixItems")
    if prefix is not None:
        # The prefix decode already honors ``minItems`` and ``maxItems``.
        positional = _from_prefix_items(prefix, node, ctx)
        extra = _array_constraints(node, ctx)
        return All(*extra, positional) if extra else positional

    items = node.get("items")
    if items is True:
        items = None
    elif items is not None and items is not False and not isinstance(items, dict):
        # The Draft-4 positional form ``items: [schema, ...]`` is not supported;
        # the supported positional form is ``prefixItems``. Refuse it cleanly
        # rather than leaking a TypeError from the node decoder.
        message = (
            "JSON Schema array 'items' must be an object; the positional list "
            "form is not supported (use 'prefixItems')"
        )
        raise SchemaError(message)

    min_items = _item_count(node, "minItems")
    max_items = _item_count(node, "maxItems")
    bounded = min_items is not None or max_items is not None
    has_contains = "contains" in node
    has_unique = node.get("uniqueItems") is True

    if items is False:
        # ``items: false`` with no ``prefixItems``: no element is allowed, so
        # only the empty array validates (an empty sequence schema is exactly
        # that).
        sequence: Any = []
    elif items is None:
        # No item schema: any list. Length, uniqueItems, and contains still apply,
        # so a constrained array accepts any element ([object]) but must satisfy
        # them.
        if not bounded and not has_contains and not has_unique:
            return list
        sequence = [object]
    elif items.keys() == {"anyOf"}:
        # The encoder renders a multi-item sequence schema ([int, str]) as an
        # ``items`` carrying only an ``anyOf``; decode that shape back to the
        # branch list. Any sibling keyword beside the ``anyOf`` makes it a
        # normal node whose facets must all apply, handled below.
        sequence = [_from_node(sub, ctx, open_objects=True) for sub in items["anyOf"]]
    else:
        sequence = [_from_node(items, ctx)]

    before = _array_constraints(node, ctx)
    after = [Length(min=min_items, max=max_items)] if bounded else []
    if before or after:
        return All(*before, sequence, *after)

    return sequence


def _array_constraints(node: dict[str, Any], ctx: _Decode) -> list[Any]:
    """Collect the ``uniqueItems`` and ``contains`` checks an array node carries.

    They judge the array as it came in, so they go ahead of the item schemas in
    an ``All``: an item schema can fill in a default, and two items that differ
    only by an absent key would then look alike. Both pass their input through
    unchanged, and leave anything that is not an array to the check after them.
    """
    constraints: list[Any] = []
    if node.get("uniqueItems") is True:
        constraints.append(_JsonUnique())
    if "contains" in node:
        constraints.append(_from_contains(node, ctx))

    return constraints


def _from_contains(node: dict[str, Any], ctx: _Decode) -> Any:
    """Build a contains check, honoring ``minContains``/``maxContains`` counts.

    JSON Schema ``contains`` requires at least one element to match a subschema
    (the spec default of ``minContains: 1``); a count bound sets how many. This
    is schema-matching, not membership, so it must not decode to probatio's
    ``Contains`` (which tests whether a literal value is an element). The
    counting validator carries the right semantics for the plain case too.
    """
    # ``maxContains`` caps the matches, so a closed item object would count fewer
    # of them than the document does and let through an array it forbids.
    if "maxContains" in node:
        item = _from_node(node["contains"], ctx, open_objects=True)
    else:
        item = _from_node(node["contains"], ctx)
    min_count = _item_count(node, "minContains")
    max_count = _item_count(node, "maxContains")
    return _ContainsCount(item, 1 if min_count is None else min_count, max_count)


def _item_count(node: dict[str, Any], key: str) -> int | None:
    """Read a non-negative integer item-count bound (``minItems``/``maxItems``), or None.

    A non-integer or negative bound would otherwise leak a TypeError from the
    ``Length`` check or silently validate data under a malformed count, so it is
    refused at decode with a clean ``SchemaError``. The JSON Schema count keywords
    are non-negative integers. JSON has one number type, and ``2.0`` is the
    integer 2 there, so a whole float reads as that integer.
    """
    value = node.get(key)
    if value is None:
        return None

    if isinstance(value, float) and value.is_integer():
        value = int(value)

    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        message = f"JSON Schema {key!r} must be a non-negative integer, got {value!r}"
        raise SchemaError(message)

    return value


def _numeric(node: dict[str, Any], key: str) -> Any:
    """Read a numeric bound (``minimum``/``multipleOf``/...), or None.

    Reject bad bounds while decoding, before they can leak as comparison or
    modulo errors during validation.
    """
    value = node.get(key)
    if value is None or (
        isinstance(value, int | float) and not isinstance(value, bool)
    ):
        return value
    message = f"JSON Schema {key!r} must be a number, got {type(value).__name__}"
    raise SchemaError(message)


def _safe_pattern(pattern: Any) -> Any:
    """Reject a catastrophically backtracking ``pattern`` from an untrusted schema.

    The pattern may come from an untrusted document. Reject non-strings,
    catastrophic patterns, and invalid regular expressions while decoding.
    """
    if not isinstance(pattern, str):
        message = (
            f"JSON Schema 'pattern' must be a string, got {type(pattern).__name__}"
        )
        raise SchemaError(message)

    if is_catastrophic(pattern):
        message = (
            f"refusing to compile a potentially catastrophic regular "
            f"expression from an untrusted schema: {pattern!r}"
        )
        raise SchemaError(message)

    try:
        compile_ecma_pattern(pattern)
    except (re.error, ValueError, OverflowError) as exc:
        # ``ValueError`` too: an inline ``(?u)`` clashes with the ``re.ASCII`` the
        # pattern is compiled with to read the ECMA way. And ``OverflowError``:
        # a repeat count past what the engine can hold (``a{4294967296}``).
        message = (
            f"JSON Schema 'pattern' is not a valid regular expression: {pattern!r}"
        )
        raise SchemaError(message) from exc

    return pattern


def _from_string(node: dict[str, Any]) -> Any:
    """Render a JSON Schema string, attaching format and length constraints.

    A ``format`` that names a probatio validator (``date-time``, ``ipv4``,
    ``uuid``, and the rest of ``_FROM_FORMATS``) becomes that validator, and
    ``contentEncoding: base64`` becomes ``Base64`` (so a ``Base64`` round-trips);
    everything else stays a plain string with the length and pattern constraints.
    """
    # ``format`` comes from an untrusted document; a non-string value (a dict, say)
    # is not a hashable lookup key and is not a known format, so treat it as absent.
    fmt = node.get("format", "")
    base = _FROM_FORMATS.get(fmt, str) if isinstance(fmt, str) else str

    # ``contentEncoding: base64`` (JSON Schema) and ``format: byte`` (OpenAPI)
    # both mean a base64 string.
    if base is str and (
        node.get("contentEncoding") == "base64" or node.get("format") == "byte"
    ):
        base = Base64()

    constraints: list[Any] = []
    if "minLength" in node or "maxLength" in node:
        constraints.append(
            Length(
                min=_item_count(node, "minLength"), max=_item_count(node, "maxLength")
            ),
        )
    if "pattern" in node:
        constraints.append(_JsonPattern(_safe_pattern(node["pattern"])))
    if not constraints:
        return base

    return All(base, *constraints)


def _from_number(node: dict[str, Any], *, base: Any) -> Any:
    """Render a numeric JSON Schema, attaching range and multiple constraints."""
    constraints: list[Any] = []
    if _NUMERIC_BOUND_KEYS & node.keys():
        constraints.append(_from_range(node))
    if "multipleOf" in node:
        constraints.append(_from_multiple_of(node))
    if not constraints:
        return base

    return All(base, *constraints)


def _from_multiple_of(node: dict[str, Any]) -> Any:
    """Build the ``multipleOf`` check: ``MultipleOf`` for a whole factor.

    ``MultipleOf`` takes a whole number only. A fractional factor like ``0.1`` is
    ordinary JSON Schema, and gets the decoder's own check (see
    ``_JsonMultipleOf``), which the keyword requires to be above zero.
    """
    factor = _numeric(node, "multipleOf")
    if not isinstance(factor, float) or factor.is_integer():
        return MultipleOf(factor)

    if not (math.isfinite(factor) and factor > 0):
        message = (
            f"JSON Schema 'multipleOf' must be a finite number above 0, got {factor!r}"
        )
        raise SchemaError(message)

    return _JsonMultipleOf(factor)


def _from_range(node: dict[str, Any]) -> Range:
    """Build a Range from JSON Schema minimum/maximum bounds.

    The Draft 2020-12 form makes ``minimum`` and ``exclusiveMinimum`` independent
    numbers, so when both are present the binding lower bound is the more
    restrictive one. The Draft-04 form (``exclusiveMinimum: true`` beside a
    ``minimum``) reads the same way once the boolean is resolved.
    """
    minimum, min_included = _resolve_bound(node, "minimum", "exclusiveMinimum")
    maximum, max_included = _resolve_bound(node, "maximum", "exclusiveMaximum")
    return Range(
        min=minimum,
        max=maximum,
        min_included=min_included,
        max_included=max_included,
    )


def _resolve_bound(
    node: dict[str, Any],
    inclusive_key: str,
    exclusive_key: str,
) -> tuple[Any, bool]:
    """Resolve one bound to (value, included), reconciling inclusive and exclusive.

    Handles the Draft-04 boolean ``exclusive*`` (a flag on ``minimum``) and the
    Draft 2020-12 numeric ``exclusive*`` (a bound in its own right). When both an
    inclusive and a numeric exclusive bound are present, the tighter one wins.
    """
    inclusive = _numeric(node, inclusive_key)
    raw_exclusive = node.get(exclusive_key)

    # Draft-04: ``exclusiveMinimum: true`` flips ``minimum`` to exclusive. The
    # boolean form is only meaningful beside its inclusive partner (Draft 4
    # requires it); without one there is no bound to flip, so the document is
    # malformed and silently producing no constraint would widen it.
    if isinstance(raw_exclusive, bool):
        if inclusive is None:
            message = (
                f"JSON Schema boolean {exclusive_key!r} (Draft 4 form) requires "
                f"{inclusive_key!r} beside it"
            )
            raise SchemaError(message)
        return inclusive, not raw_exclusive

    exclusive = _numeric(node, exclusive_key)
    if exclusive is None:
        return inclusive, True
    if inclusive is None:
        return exclusive, False

    # Both present (Draft 2020-12): keep the tighter lower/upper bound.
    if inclusive_key == "minimum":
        return (exclusive, False) if exclusive >= inclusive else (inclusive, True)
    return (exclusive, False) if exclusive <= inclusive else (inclusive, True)
