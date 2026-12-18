"""The JSON Schema encoder: ``to_json_schema``.

``to_json_schema`` renders a schema as a JSON Schema dictionary. Anything it does
not recognize becomes an open schema (``{}``) rather than an error. A ``$ref`` the
decoder built goes back out as a ``$ref`` to a definition under ``$defs``, keeping
the definition's name where it had one.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar, cast, get_args, get_origin

if TYPE_CHECKING:
    from collections.abc import Iterable

    from probatio._engine import ExtraPolicy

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
from probatio.codecs._mapping_keys import (
    KeyKind,
    MappingKey,
    MappingKeys,
    classify_mapping,
)
from probatio.codecs._shared import (
    DEFS_POINTER,
    MIXED_ITEMS,
    UNIQUE_REASON,
    UNREPRESENTABLE,
    DecodedDialect,
    ExclusiveGroup,
    TypeScoped,
    UniqueChain,
    bare_bounds,
    compared_members,
    conditional_required_constraint,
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
    hoisted_scope,
    inclusive_constraints,
    inexact_renderings,
    is_bounds_validator,
    is_hashable,
    is_one_of,
    json_safe,
    key_presence_constraint,
    let_removed_properties_pass_on,
    may_match_a_name,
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
    render_self,
    render_type_scoped,
    render_typed,
    report_unpaired_values,
    settle_bounds,
    single_item_type,
    some_of_as_a_pipeline,
    standalone,
    string_format,
    tagged_format,
    temporal_format,
    with_cross_type_twins,
    wraps_items,
)
from probatio.codecs.jsonschema._nodes import _DeferredRef, _json_equal, _WhenType
from probatio.error import SchemaError
from probatio.markers import (
    Alias,
    Exclusive,
    Forbidden,
    Inclusive,
    Remove,
    Self,
    Undefined,
)
from probatio.schema import ALLOW_EXTRA, PREVENT_EXTRA, REMOVE_EXTRA, Schema
from probatio.validators import (
    All,
    AsTimedelta,
    Boolean,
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
    Union,
    Unique,
    Upper,
    Url,
)
from probatio.validators import Any as AnyValidator

_PRIMITIVE_TYPES: dict[type, str] = {
    bool: "boolean",
    int: "integer",
    float: "number",
    str: "string",
    type(None): "null",
}


_STRING_FUNCS = frozenset({Lower, Upper, Capitalize, Title, Strip})


# ``Boolean`` is a ``message`` factory, so each ``Boolean()`` is a fresh wrapper.
# They all share ``__wrapped__`` (the undecorated function), which is the stable
# identity to match against. ``functools.wraps`` sets ``__wrapped__`` at runtime,
# where the factory's call type does not advertise it, so read it via ``getattr``
# (no default: ``Boolean`` always carries it, and a None fallback could collide with
# a node that has no ``__wrapped__`` at the identity check below).
_BOOLEAN_FUNC = getattr(Boolean, "__wrapped__")  # noqa: B009


@dataclass(frozen=True)
class _Options:
    """The per-call ``to_json_schema`` options, read at every node."""

    strict: bool = False
    custom: Any = None


# The active options during one ``to_json_schema`` call. A ``ContextVar`` carries
# them to every node without threading two more arguments through the whole
# recursive encoder; ``to_json_schema`` sets it on entry and resets it on exit.
# The default is ``None`` (not a shared instance) so nothing mutable is shared.
_OPTIONS: contextvars.ContextVar[_Options | None] = contextvars.ContextVar(
    "_OPTIONS",
    default=None,
)


def _options() -> _Options:
    """Return the active options, or the plain defaults outside a conversion."""
    return _OPTIONS.get() or _Options()


def to_json_schema(
    schema: Any,
    *,
    strict: bool = False,
    custom_serializer: Any = None,
) -> dict[str, Any]:
    """Convert a schema (or ``Schema``) into a JSON Schema dictionary.

    The document describes the values to send. A validator that converts to a
    JSON type renders that type (``Coerce(int)`` is an ``integer``), and one that
    parses into a Python object renders the form it reads (``FromEpoch()`` is a
    ``number``), so a value the schema only accepts by converting it may not
    pass the document.

    By default a construct with no JSON Schema form widens to an open schema
    (``{}``). With ``strict=True`` such a construct raises ``SchemaError`` instead,
    so a lossy conversion is caught rather than silently accepted.

    ``custom_serializer`` is called first for each node and may return a dict to
    override the default rendering, or the ``UNSUPPORTED`` sentinel to defer, the
    same hook ``to_openapi`` takes.

    A raw schema that references itself (a dict holding itself as a value, rather
    than the supported ``Self`` marker) has no finite rendering, so the runaway
    recursion is caught and reported as a clean ``SchemaError`` instead of a bare
    ``RecursionError``.
    """
    token = _OPTIONS.set(_Options(strict=strict, custom=custom_serializer))
    try:
        with describing_scope(custom_serializer):
            return _convert_document(schema)
    except RecursionError as exc:
        message = (
            "schema is too deeply nested or references itself; use the Self "
            "marker for a recursive schema"
        )
        raise SchemaError(message) from exc
    finally:
        _OPTIONS.reset(token)


def _convert_document(schema: Any) -> dict[str, Any]:
    """Render the whole document, with the definitions its references need.

    A scope a nested ``Self`` refers to, and the target of a decoded ``$ref``,
    are rendered once, into ``$defs`` at the root, and referenced from where they
    stand. A document that already carries a ``$defs`` of its own (a custom
    serializer can return one) is merged into; one that already uses one of the
    names is refused, since the references to it are written by then and
    rendering again would read every container in the schema a second time.

    A definition nothing refers to any more, because the construct around its
    reference widened after all, is left out (see ``reachable_definitions``).
    One a custom serializer wrote is the serializer's, and always stays.
    """
    with encoding_root(schema) as state:
        document = _convert(schema, required_default=False, extra=PREVENT_EXTRA)

    definitions = reachable_definitions(document, state.definitions, DEFS_POINTER)
    if not definitions:
        return document

    existing = document.get("$defs", {})
    if not isinstance(existing, dict):
        message = (
            "to_json_schema cannot add the definitions of a nested Self or a "
            "decoded $ref to a document whose $defs is not an object"
        )
        raise SchemaError(message)

    taken = sorted(existing.keys() & definitions.keys())
    if taken:
        message = (
            "to_json_schema names the definitions of a nested Self or a decoded "
            f"$ref {', '.join(taken)}, which the document's own $defs already uses"
        )
        raise SchemaError(message)

    return {**document, "$defs": {**existing, **definitions}}


def _open(reason: str) -> dict[str, Any]:
    """Render an open schema for a construct with no JSON Schema form.

    In strict mode the silent widening is an error (the construct's constraint
    would be dropped); otherwise it widens to accept-anything, the default
    best-effort behavior.
    """
    if _options().strict:
        message = (
            f"to_json_schema cannot represent {reason}; it would widen to an "
            "open schema (pass strict=False to allow it)"
        )
        raise SchemaError(message)

    note_widening()
    return {}


def _imprecise(reason: str) -> None:
    """Report a rendering that is kept but says a little more than the schema.

    Unlike ``_open`` the rest of the document stands, one shade looser than what
    it describes. Strict mode refuses it all the same, since a caller asking for
    strict wants the document to be exact. Mirrors ``to_openapi``'s ``_imprecise``.
    """
    if not _options().strict:
        note_widening()
        return

    message = (
        f"to_json_schema cannot represent {reason} exactly; the rendering is wider "
        "than the schema (pass strict=False to allow it)"
    )
    raise SchemaError(message)


def _convert(
    node: Any, *, required_default: bool, extra: ExtraPolicy
) -> dict[str, Any]:
    """Dispatch a schema node to the right JSON Schema renderer.

    ``extra`` is the extra-key policy in force, the engine's own value, so a
    mapping can render open or closed and a pipeline can tell a mapping that
    drops keys (``REMOVE_EXTRA``) from one that keeps them.
    """
    # A ``Schema`` subclass with its own ``__call__`` is not unwrapped: the
    # override decides what it accepts, and the gate below widens it once the
    # custom hook has had its say. Nor is one the custom hook claims, or that
    # describes itself.
    if (
        isinstance(node, Schema)
        and overridden_base(node) is None
        and not has_its_own_say(node)
    ):
        return hoisted_scope(
            lambda: _convert(
                node.schema, required_default=node.required, extra=node.extra
            ),
            node,
        )

    if isinstance(node, _WhenType) and overridden_base(node) is None:
        # Ahead of the custom serializer: the wrapper is only the decoder's
        # carrier, and the serializer still gets its say on the contents.
        return render_type_scoped(node, _JSON_SCHEMA_DIALECT)

    custom = _options().custom
    if custom is not None:
        claimed = custom_field(node, custom)
        if claimed is not None:
            return claimed

    # The author's description of the node comes before anything read off the
    # node itself, and renders as if it were written here.
    description = description_of(node)
    if description is not None:
        with describing(node):
            return _convert(description, required_default=required_default, extra=extra)

    base = overridden_base(node)
    if base is not None:
        return _open(overridden_call(node, base))

    if isinstance(node, dict):
        return _convert_mapping(node, required_default=required_default, extra=extra)

    if isinstance(node, list | tuple | set | frozenset):
        return _convert_sequence(node, required_default=required_default, extra=extra)

    return _convert_leaf(node, extra=extra)


def _child(node: Any) -> dict[str, Any]:
    """Convert a validator-internal node with default (non-required, closed) settings.

    Used where the validation engine does *not* hand the enclosing schema's
    required/extra policy on: ``Msg``, ``Contains`` and ``ExactSequence`` compile
    their contents under their own policy. Structural nesting (a dict value, a
    list element) inherits both, and threads them through ``_convert`` instead.
    """
    return _convert(node, required_default=False, extra=PREVENT_EXTRA)


def _branch(node: Any, *, extra: ExtraPolicy) -> dict[str, Any]:
    """Convert a combinator branch, or the schema a ``Maybe`` wraps.

    The engine rebinds a combinator and a ``Maybe`` under the enclosing schema's
    extra-key policy, so a mapping inside one is as open as the mapping around
    it. The required policy is not handed on: a combinator carries its own.
    """
    return _convert(node, required_default=False, extra=extra)


class _Groups:
    """Accumulates the group-marker memberships found while walking a mapping."""

    def __init__(self, abandoned: frozenset[str] = frozenset()) -> None:
        """Start with no groups recorded, ignoring the ones already abandoned."""
        # A group with an unrenderable member is not rendered at all; see
        # ``MappingKeys.abandoned_groups``.
        self.abandoned = abandoned
        self.required_any: list[list[str]] = []
        # Each group holds one entry per member: the names that satisfy it.
        self.inclusive: dict[str, list[list[str]]] = {}
        self.exclusive: dict[str, ExclusiveGroup] = {}

    def add_required_any(self, names: list[str]) -> None:
        """Record a group of names of which at least one must be present."""
        self.required_any.append(names)

    def add_alias(self, marker: Alias) -> None:
        """Record a required ``Alias`` (one of its names must be present).

        A ``default`` fills the empty case, so a required Alias carrying one does
        not actually demand a name (the same rule as ``Required`` with a default
        and a required-with-default ``Exclusive`` group); it adds no constraint.
        """
        if marker.required and isinstance(marker.default, Undefined):
            self.add_required_any(list(marker.input_names))

    def _keeps(self, group: str) -> bool:
        """Whether a group still renders, or lost a member and so renders not at all."""
        return group not in self.abandoned

    def add_inclusive(self, marker: Inclusive, names: list[str]) -> None:
        """Record an ``Inclusive`` member (all-or-none within its group).

        ``names`` is what satisfies the member: one name for a literal key, several
        for a key schema over literals, any of which counts as the member.
        """
        if self._keeps(marker.group_of_inclusion):
            self.inclusive.setdefault(marker.group_of_inclusion, []).append(names)

    def add_exclusive(self, marker: Exclusive, names: list[str]) -> None:
        """Record an ``Exclusive`` member (at most one present within its group)."""
        if not self._keeps(marker.group_of_exclusion):
            return
        group = self.exclusive.setdefault(marker.group_of_exclusion, ExclusiveGroup())
        group.members.append(names)
        group.required = group.required or marker.group_required
        group.has_default = group.has_default or not isinstance(
            marker.default, Undefined
        )

    def constraints(self) -> list[dict[str, Any]]:
        """Build the ``allOf`` object-level constraints (at-least-one and exclusive groups).

        ``Inclusive`` groups are not here: they render as a ``dependentRequired``
        sibling (see ``dependent_required``), the idiomatic all-or-none keyword.
        """
        constraints: list[dict[str, Any]] = [
            # At least one of the group's names must be present.
            {"anyOf": [{"required": [name]} for name in names]}
            for names in self.required_any
        ]
        constraints += [
            exclusive_constraint(group) for group in self.exclusive.values()
        ]
        # An ``Inclusive`` group normally renders as the ``dependentRequired``
        # sibling below, but one holding a member that covers several names cannot
        # be said that way and lands here instead.
        constraints += self._inclusive()[1]
        return [constraint for constraint in constraints if constraint]

    def dependent_required(self) -> dict[str, list[str]]:
        """Merge every all-literal ``Inclusive`` group into one ``dependentRequired``.

        Group memberships are disjoint, so the merged map's connected components
        recover the original groups on decode.
        """
        return self._inclusive()[0]

    def _inclusive(self) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
        """Render the ``Inclusive`` groups, split by what can say them.

        Both callers above want one half of this, and neither runs before the other,
        so it is computed on demand rather than cached across them.
        """
        return inclusive_constraints(self.inclusive.values())


def _convert_mapping(  # noqa: PLR0912, PLR0915 - one branch per kind of mapping key
    node: dict[Any, Any],
    *,
    required_default: bool,
    extra: ExtraPolicy,
) -> dict[str, Any]:
    """Render a mapping schema as a JSON Schema object.

    Nested dict values and variable-key values inherit the enclosing schema's
    required/extra policy, mirroring the validation engine, so a nested object
    keeps its own ``required`` list and open/closed shape. The group markers
    (``Alias``, ``Inclusive``, ``Exclusive``) and a required ``Any`` key add
    object-level constraints, combined under ``allOf``.
    """
    # ``REMOVE_EXTRA`` accepts extra keys on input (it strips them from the
    # output), so for input-side fidelity it renders open like ``ALLOW_EXTRA``,
    # not closed like the strict default. A callable policy may keep any key it
    # is asked about, so it renders open too, and since it may also reject one,
    # that is wider than the schema whenever a name can reach it.
    allow_extra = callable(extra) or extra in (ALLOW_EXTRA, REMOVE_EXTRA)
    if callable(extra) and policy_sees_a_name(node):
        _imprecise("a per-key extra= callable")
    properties: dict[Any, Any] = {}
    required: list[Any] = []
    # Multiple variable keys ({str: int, int: str}) merge into one
    # ``additionalProperties`` schema; ``allow_extra`` seeds the default.
    variable_values: list[dict[str, Any]] = []
    # ...and their *key* validators, which become ``propertyNames``: the mirror of
    # the constraint ``from_json_schema`` reads back out of that keyword. Kept raw
    # and rendered only once it is known they are needed (see
    # ``property_names_for``).
    variable_keys: list[MappingKey] = []
    # The raw keys as well. A rendered key schema cannot answer "does this cover
    # every property name": an unrepresentable callable renders ``{}`` exactly as
    # ``object`` does, and the two want opposite answers.
    variable_key_names: list[Any] = []
    # The variable keys that keep what they match, each with its value schema. A
    # ``Remove`` is left out: it never rejects, it passes the key on, so it does
    # not stand between a property and the extra-key policy.
    keeping_keys: list[tuple[Any, dict[str, Any]]] = []
    # The variable ``Remove`` keys that may match a name, and their value
    # schemas: what a name can still hold when a ``Forbidden`` key rejects
    # everything after them.
    removing_keys: list[Any] = []
    removing_values: list[dict[str, Any]] = []
    # The properties a ``Remove`` key wrote, which are finished once the object's
    # ``additionalProperties`` is known.
    removed: dict[str, dict[str, Any]] = {}
    # Every key read once, marker chain and all, with the facts that depend on all
    # of them: precedence does not follow declaration order, so a name two keys
    # can match, and which of them the engine tries first, is known up front.
    keys = classify_mapping(node, required_default=required_default)
    groups = _Groups(keys.abandoned_groups)
    for entry in keys.entries:
        marker = entry.marker
        name = entry.name
        if isinstance(marker, Forbidden):
            # Checked before the value is rendered: the engine never validates it,
            # so it says nothing about what the object accepts, and a value with
            # no JSON Schema form must not make strict mode refuse. One that
            # matches by shape names no property; ``forbids_every_other_name``
            # weighs it once every key is known, since what it rejects depends on
            # the others.
            forbid_listed_names(
                entry, properties, keys, nothing=lambda: False, widen=_open
            )
            continue

        value_schema = _convert(
            entry.value, required_default=required_default, extra=extra
        )

        if entry.kind is KeyKind.NAMES:
            # ``Any`` over literal names is a fixed set of properties, not a
            # variable key. Collapsing it to ``additionalProperties`` would hide
            # the names from the reader of the schema.
            unclaimed = [listed for listed in entry.names if listed not in properties]
            _emit_any_key(
                entry,
                _decorate_property(value_schema, entry),
                properties,
                groups,
                keys,
            )
            if isinstance(marker, Remove):
                # Only the properties this key wrote. One that was there already
                # belongs to the key that declared it.
                removed.update({listed: properties[listed] for listed in unclaimed})
            continue

        if entry.kind is KeyKind.SHAPE:
            # A type/callable key is a variable key. ``Remove`` still validates a
            # present value before dropping it, so its value schema still applies
            # to the keys it matches, the same as a plain variable key.
            if entry.demands:
                # No keyword says "some property matching this must exist", so
                # the document accepts an object without one.
                _open("a required key matched by shape rather than by name")

            _record_variable_key(
                entry, value_schema, variable_values, variable_keys, variable_key_names
            )
            if isinstance(marker, Remove):
                if may_match_a_name(name):
                    removing_keys.append(name)
                    removing_values.append(value_schema)
            else:
                keeping_keys.append((name, value_schema))
            continue

        if entry.kind is KeyKind.NAMELESS:
            # A non-string literal key never matches a JSON object key (those are
            # strings), so emitting ``properties[name]`` would render an entry
            # ``json.dumps`` coerces to a string the schema does not actually
            # match. Skip it deliberately rather than emit a misleading property.
            # A required one rejects every object, though, and the document
            # cannot say that.
            if entry.demands:
                _open("a required key no property name can be")
            continue

        if isinstance(marker, Remove):
            # A removed key is stripped from the output, but a present value is
            # validated first, so input carrying it is valid: emit it as an
            # optional property (never rejected as an extra key).
            # A dict of its own, so the property can be told from one a later key
            # writes, whatever a custom serializer hands back.
            properties[name] = removed[name] = dict(value_schema)
            continue

        _emit_named_key(
            entry,
            _decorate_property(value_schema, entry),
            properties,
            required,
            groups,
        )

    additional: Any
    if forbids_every_other_name(keys, closed=not allow_extra, widen=_open):
        # Only the ``Remove`` keys tried before it still let a name through; every
        # other variable key is never reached, so its key and value schemas say
        # nothing about the object. No key schema is left for ``propertyNames``:
        # a ``Remove`` that matches every name has none, and one that does not was
        # just reported as a widening.
        keeping_keys = []
        variable_keys = []
        variable_key_names = removing_keys
        additional = either(removing_values) if removing_values else False
    else:
        additional = _additional_properties(
            variable_values, keeping_keys, allow_extra=allow_extra
        )
    let_removed_properties_pass_on(
        keys,
        properties,
        removed,
        additional,
        exact=passing_on_is_exact(
            variable_key_names,
            [key for key, _ in keeping_keys],
            open_policy=allow_extra,
        ),
        widen=_open,
    )

    result: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": additional,
    }
    # A declared property is matched ahead of the variable keys and never sees
    # them, and an open mapping lets an unmatched key through with any value.
    property_names = property_names_for(
        variable_key_names,
        variable_keys,
        render=_child,
        every_name_reaches_them=not (properties or allow_extra),
        widen=_open,
    )
    if property_names is not None:
        result["propertyNames"] = property_names
    if required:
        result["required"] = required
    dependent = groups.dependent_required()
    if dependent:
        result["dependentRequired"] = dependent
    constraints = groups.constraints()
    if constraints:
        result["allOf"] = constraints

    return result


def _emit_named_key(
    entry: MappingKey,
    decorated: dict[str, Any],
    properties: dict[Any, Any],
    required: list[Any],
    groups: _Groups,
) -> None:
    """Place a decorated property and record any group membership it carries."""
    marker = entry.marker
    name = entry.name
    if isinstance(marker, Alias):
        # An aliased key is accepted under any of its names, so each renders as a
        # property; the "one name must be present" rule (for a required Alias)
        # becomes an object-level constraint.
        for alias_name in marker.input_names:
            properties[alias_name] = decorated
        # A canonical name the alias does not accept is still claimed by it, so
        # the object must let it through with any value.
        if entry.claimed is not None:
            properties[entry.claimed] = {}
        groups.add_alias(marker)
        return

    properties[name] = decorated
    if isinstance(marker, Inclusive):
        groups.add_inclusive(marker, [name])
    elif isinstance(marker, Exclusive):
        groups.add_exclusive(marker, [name])
    # A ``Required`` marker carrying a default does not demand presence (the
    # default fills the key in), so it stays out of ``required``; the ``default``
    # keyword already conveys it.
    elif entry.demands:
        required.append(name)


def _emit_any_key(
    entry: MappingKey,
    decorated: dict[str, Any],
    properties: dict[Any, Any],
    groups: _Groups,
    keys: MappingKeys,
) -> None:
    """Place one property per name an ``Any`` key lists, and its presence rule.

    ``Required(Any("a", "b"))`` accepts either name and demands at least one of
    them, the same object-level constraint a required ``Alias`` adds. A
    ``Remove`` key validates a present value but never demands one.

    A group marker on such a key joins the group as a *single* member that any of
    the names satisfies, which is how the engine reads it, so the whole key counts
    once rather than once per name.

    The engine matches a literal key ahead of any validator key, so a name a
    literal key already declares keeps that key's value schema, whatever the
    declaration order. Overwriting it would reject values the mapping accepts.

    A name the engine may hand to another matching key first gets an open
    property: this key's value schema does not describe a value that key takes.

    For the same reason a presence rule is only written when this key owns every
    name it lists: where another key can match one, the engine may never let this
    one see it, and the rule would disagree with validation in both directions.
    """
    marker = entry.marker
    names = entry.names
    for name in names:
        if name in properties:
            continue

        # A copy each, so a caller that edits one emitted property does not
        # silently edit the others this key expanded into.
        properties[name] = (
            _open("a property for a name another key is tried for first")
            if name in keys.handed_elsewhere
            else dict(decorated)
        )

    grouped = isinstance(marker, Inclusive | Exclusive)
    if (grouped or entry.demands) and not keys.contested.isdisjoint(names):
        # Dropping the rule widens the document, which is what strict mode exists
        # to refuse; otherwise it is the best-effort default.
        _open("a presence rule for a name another key can also match")
        return

    if isinstance(marker, Inclusive):
        groups.add_inclusive(marker, names)
        return
    if isinstance(marker, Exclusive):
        groups.add_exclusive(marker, names)
        return

    if entry.demands:
        groups.add_required_any(names)


def _additional_properties(
    variable_values: list[dict[str, Any]],
    keeping_keys: list[tuple[Any, dict[str, Any]]],
    *,
    allow_extra: bool,
) -> Any:
    """Combine the variable-key value schemas into one ``additionalProperties``.

    No variable key falls back to the extra policy (open or closed). One renders
    as its value schema; several ({str: int, int: str}) merge into an ``anyOf``
    so no pair is silently dropped.

    An *open* mapping keeps its variable-key value schema as long as *some* key
    covers every property name, which a plain ``str`` key does: no name can miss
    it, so the extra policy never comes into play and the value schemas describe
    every property there is. Only partial keys are different. ``{int: int}`` with
    ``ALLOW_EXTRA`` accepts ``{"a": None}``, because "a" matches no schema key and
    the policy lets it through with any value, so rendering it as
    ``additionalProperties: {"type": "integer"}`` would reject what the mapping
    accepts. There the object renders open instead.

    ``keeping_keys`` holds the keys themselves beside their value schemas, not
    their rendered schemas, and that is load-bearing: a callable with no JSON
    Schema form renders ``{}`` just as ``object`` does, so the rendering cannot
    tell a key that matches everything from one that merely could not be written
    down. A ``Remove`` is not among them. It passes on a value it does not match,
    so ``{Remove(str): int}`` with ``ALLOW_EXTRA`` accepts any value under any
    name, however universal its key is.
    """
    if not variable_values:
        return allow_extra

    if allow_extra and not any(
        covers_every_property_name(key) for key, _ in keeping_keys
    ):
        # The value schemas go with the key constraint, and strict mode refuses a
        # silent drop. ``property_names_for`` reports the *key* side; this is the
        # value side, and only when there is something to lose. An accept-anything
        # value renders ``{}``, which ``additionalProperties: true`` already says,
        # and so does a mapping whose only variable keys are ``Remove`` keys.
        if any(value != {} for _, value in keeping_keys):
            _open("a variable key's value schema on an open mapping")
        return True
    if len(variable_values) == 1:
        return variable_values[0]

    report_unpaired_values(variable_values, widen=_open)
    return {"anyOf": variable_values}


def _record_variable_key(
    entry: MappingKey,
    value_schema: dict[str, Any],
    values: list[dict[str, Any]],
    keys: list[MappingKey],
    names: list[Any],
) -> None:
    """Record one variable key: its value schema, the key itself, and as a constraint.

    A universal key is deliberately not a constraint. It constrains nothing, so
    the mapping can emit no ``propertyNames`` at all, and asking for a rendering
    would report a widening that is not happening: ``Extra`` has no leaf form, so
    strict mode refused a mapping that renders exactly, as ``additionalProperties``.
    """
    values.append(value_schema)
    names.append(entry.name)
    if not covers_every_property_name(entry.name):
        keys.append(entry)


def _decorate_property(prop: dict[str, Any], entry: MappingKey) -> dict[str, Any]:
    """Attach a key's description, default, and secret flag to its rendered value."""
    if entry.description is not None:
        prop = {**prop, "description": entry.description}
    # ``Optional``, ``Required``, ``Alias``, ``Inclusive``, and ``Exclusive`` all
    # carry a ``default``; the others do not.
    factory = getattr(entry.marker, "default", None)
    if factory is not None and not isinstance(factory, Undefined):
        # ``default`` is annotation-only, so a non-JSON default (a ``datetime``,
        # say) is omitted rather than emitted raw and crashing ``json.dumps``.
        default = json_safe(factory())
        if default is not UNREPRESENTABLE:
            prop = {**prop, "default": default}
    if entry.secret:
        # ``writeOnly`` is JSON Schema's marker for a secret (a password field).
        prop = {**prop, "writeOnly": True}

    return prop


def _convert_sequence(
    node: Any,
    *,
    required_default: bool = False,
    extra: ExtraPolicy = PREVENT_EXTRA,
) -> dict[str, Any]:
    """Render a sequence/set schema as a JSON Schema array.

    A list or tuple element inherits the enclosing schema's required/extra
    policy, mirroring the validation engine (a set holds only hashable leaves,
    so its policy is moot). Combinator branches reach ``_convert_sequence``
    through ``_branch``, which hands on the extra policy but not the required
    one, matching the engine.
    """
    items = [
        _convert(element, required_default=required_default, extra=extra)
        for element in ordered_values(node)
    ]

    result: dict[str, Any] = {"type": "array"}
    if len(items) == 1:
        result["items"] = items[0]
    elif items:
        result["items"] = {"anyOf": items}
    else:
        # An empty sequence schema (``Schema([])``) accepts only the empty list,
        # not any array, so forbid every element rather than leave it open.
        result["maxItems"] = 0

    return result


def _convert_leaf(node: Any, *, extra: ExtraPolicy) -> dict[str, Any]:
    """Render a leaf node: a type, a literal, or a validator.

    ``extra`` is the enclosing extra-key policy, which a combinator or a
    ``Maybe`` hands on to a mapping inside it.
    """
    if node is Self:
        # ``Self`` means "the enclosing schema", the recursive reference the
        # decoder already reads back. At the document root that is ``$ref: "#"``.
        # A ``Self`` inside a nested scope refers to that scope instead, which a
        # reference to the root would get wrong in both directions, so the scope
        # is hoisted into ``$defs`` and referenced by name.
        return render_self()

    if isinstance(node, _DeferredRef):
        # A decoded ``$ref`` goes back out as one, to its target under ``$defs``.
        return hoisted_reference(node, node.pointer, partial(_child, node.schema))

    # The validators ``from_json_schema`` builds re-emit the keyword they were
    # decoded from, so a decoded schema round-trips.
    renderer = decoded_renderer(node)
    if renderer is not None:
        return renderer(node, _JSON_SCHEMA_DIALECT)

    formatted = tagged_format(node)
    if formatted is not None:
        return formatted

    generic = _convert_generic(node)
    if generic is not None:
        return generic

    if isinstance(node, type):
        return _convert_type(node)

    if node is None:
        return {"type": "null"}

    if isinstance(node, str | int | float | bool):
        # Through ``_const``, so an infinity or NaN opens instead of landing raw.
        note_cross_type_narrowing([node])
        return _const(node)

    validator = _convert_validator(node, extra=extra)
    return validator if validator is not None else _open(f"the validator {node!r}")


def _convert_generic(node: Any) -> dict[str, Any] | None:
    """Render a parameterized ``list``/``set``/``tuple``/``dict`` by its declared type.

    The schema calls the alias (``list[int](value)`` is ``list(value)``), so it
    takes any iterable and never checks the items. The type the author declared
    is still the value worth sending, so the document names it, as ``to_openapi``
    and voluptuous-openapi do. A tuple of mixed types declares no single item
    type and renders as a plain array. Anything else (a bare type,
    ``frozenset[int]``) returns None.
    """
    origin = get_origin(node)
    args = get_args(node)

    if origin in (list, set, tuple) and args:
        item_type = single_item_type(args)
        if item_type is MIXED_ITEMS:
            return {"type": "array"}
        return _convert_sequence([item_type])
    if origin is dict and len(args) == 2:
        key_type, value_type = args
        if value_type is Any or isinstance(value_type, TypeVar):
            return {"type": "object"}
        return _convert_mapping(
            {key_type: value_type}, required_default=False, extra=PREVENT_EXTRA
        )
    return None


def _convert_type(node: type) -> dict[str, Any]:
    """Render a Python type as a JSON Schema type."""
    # A metaclass may make its classes unhashable, and such a class is none
    # of the primitives.
    name = _PRIMITIVE_TYPES.get(node) if is_hashable(node) else None
    if name is not None:
        return {"type": name}

    if node is dict:
        return {"type": "object"}

    if node is list:
        return {"type": "array"}

    if node is object:
        # ``object`` accepts any value, so an open schema is faithful, not a loss.
        return {}

    if isinstance(node, type) and issubclass(node, Enum):
        # An Enum class accepts its member values on the wire (``Color`` accepts
        # ``"red"``), so it renders as an enum of those values.
        values = [member.value for member in node]
        note_cross_type_narrowing(values)
        return _enum(values)

    return _open(f"the type {node.__name__!r}")


def _convert_validator(node: Any, *, extra: ExtraPolicy) -> dict[str, Any] | None:
    """Render a combinator, or delegate to the constraint validators."""
    if isinstance(node, Coerce):
        target = node.type
        if isinstance(target, type):
            return _convert_type(target)
        return _open("a Coerce with a non-type target")

    if isinstance(node, Msg):
        # ``Msg`` only swaps the error message; the shape is the wrapped validator.
        return hoisted_scope(partial(_child, node.validator), node)

    if isinstance(node, Maybe):
        # A ``Self`` below is the wrapped schema alone: ``None`` is not part of it.
        inner = hoisted_scope(partial(_branch, node.validator, extra=extra))
        return {"anyOf": [{"type": "null"}, inner]}

    if wraps_items(node):
        # One item, a list of them, or null: what ``All(EnsureList(), [item])``
        # renders, since it accepts exactly the same values.
        return _widen_for_ensure_list(_listed_items(node, extra=extra), leading=True)

    # ``Union``/``Switch`` accept any branch (the discriminant is an
    # optimization), so they render as ``anyOf`` like ``Any``. Checked with
    # ``Any`` since both wrap ``.validators``.
    if isinstance(node, AnyValidator | Union):
        return _convert_any(
            [_branch(validator, extra=extra) for validator in node.validators]
        )

    if isinstance(node, SomeOf):
        return _convert_some_of(node, extra=extra)

    if isinstance(node, All):
        return _convert_all(node, extra=extra)

    presence = key_presence_constraint(node, dependent_required=True)
    if presence is not None:
        return presence

    conditional = conditional_required_constraint(node, modern_keywords=True)
    if conditional is not None:
        return conditional

    return _convert_constraint(node)


def _convert_any(branches: list[dict[str, Any]]) -> dict[str, Any]:
    """Render the branches of an ``Any``/``Union`` as ``anyOf``, or as less.

    One branch is exactly that branch, so it renders bare. The wrapper would also
    unsettle a round trip: ``items: {"anyOf": [x]}`` decodes to the sequence
    ``[x]``, which renders as ``items: x``, one level flatter on every trip. No
    branch at all (``Any()``) accepts nothing; an empty ``anyOf`` would say so too
    but is not a schema, since the metaschema demands at least one branch, so it
    renders as ``not: {}``, the rejection JSON Schema does spell.
    """
    if not branches:
        return {"not": {}}
    if len(branches) == 1:
        return branches[0]
    return {"anyOf": branches}


def _convert_some_of(node: SomeOf, *, extra: ExtraPolicy) -> dict[str, Any]:
    r"""Render a SomeOf for the counts JSON Schema can express, else an open schema.

    Exactly one branch (``min == max == 1``) is ``oneOf``; at least one
    (``min == 1``, ``max`` the branch count) is ``anyOf``; every branch
    (``min == max == count``) is ``allOf``. Any other count has no clean JSON
    Schema form, so it widens to an open schema.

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
    branches = [_branch(validator, extra=extra) for validator in node.validators]
    count = len(branches)

    chained = some_of_as_a_pipeline(
        node, branches, extra, converted=converted, widen=_open
    )
    if chained is not None:
        return chained

    if node.min_valid == node.max_valid == 1:
        if count > 1 and inexact_renderings() != before:
            # Taking the fallback is a widening of its own, whatever prompted it:
            # ``anyOf`` passes a value two branches match. A scope around this one
            # has to hear that even when the prompt was only a ``Self`` that turns
            # out exact, and strict mode refuses it like any other.
            _open("an exactly-one SomeOf whose branches are not all known to be exact")
            return {"anyOf": branches}

        return {"oneOf": branches}
    if node.min_valid == 1 and node.max_valid == count:
        return {"anyOf": branches}
    if node.min_valid == node.max_valid == count:
        return {"allOf": branches}
    return _open("a SomeOf with a min/max count JSON Schema cannot express")


def _convert_all(
    node: All[Any], *, extra: ExtraPolicy, chain: UniqueChain | None = None
) -> dict[str, Any]:
    """Merge an All's validators into one schema, or ``allOf`` when keys conflict.

    Merging with ``dict.update`` is the common, compact case (``All(int, Range)``
    → one object). Two validators may emit the same keyword with the same value
    (``All(str, Match(...))``: both say ``type: string``), which merges without
    loss. When they disagree (``All(Any(...), Any(...))`` both emit ``anyOf``), a
    plain update would drop the earlier one and widen the schema, so the render
    falls back to ``allOf``, which keeps every facet, since a value must satisfy
    them all.

    Agreement has to merge for a round trip to settle: a decoded ``{"type":
    "string", "pattern": ...}`` is ``All(str, pattern)``, and rendering that as an
    ``allOf`` would wrap the document one level deeper on every trip, forever.

    Agreement is judged under JSON's type model, since the document is read by a
    JSON Schema consumer: ``const: 1`` and ``const: true`` are different values
    there, however Python compares them, so they keep their own branches.

    ``chain`` is what the parts before this ``All`` did to the items, when it is
    a part of another: its own parts carry on in the same chain (see
    ``UniqueChain``).
    """
    validators = list(node.validators)
    # A leading EnsureList says nothing on its own; what it means is the extra
    # branches below, so it is read from there rather than converted and lost.
    # The custom hook still gets first refusal: an override for that node is the
    # caller's answer, not ours. A subclass with its own ``__call__`` is not read
    # as one: it is converted like any other part, and ``_convert`` widens it.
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
    claimed = claimed_on_the_way(head, _options().custom) if head is not None else None
    leading = head is not None and claimed is None

    members = validators[1:] if head is not None else validators
    # ``EnsureList(item)`` at the head is ``EnsureList()`` and then ``[item]``:
    # its items run first, so they count as the first part of the pipeline.
    items_head = first_rendered if leading and wraps_items(first_rendered) else None
    pipeline = [items_head, *members] if items_head is not None else members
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
    members = pipeline[1:] if items_head is not None else pipeline

    chain = chain if chain is not None else UniqueChain()
    listed = None
    if items_head is not None:
        # A head read through its description renders its item with that
        # description still in force, as rendering it in place would.
        with describing_chain(first):
            listed = _listed_items(items_head, extra=extra)
        chain.follow([items_head.validator])
        if items_head is not first:
            chain.changed = True
    parts = pipeline_parts(
        members,
        _options().custom,
        render=partial(_all_part, extra=extra, chain=chain),
        widen=_open,
        after_a_part=head is not None or follows_a_part(node),
        items_described=items_head is not None or claimed is not None,
    )
    if claimed is not None:
        parts.insert(0, claimed)
    if listed is not None:
        parts.insert(0, listed)
    # A part with its own ``__call__`` never reaches ``_all_part``, and nobody
    # knows what it hands on, so a ``Unique`` after this ``All`` has no say.
    if any(overridden_base(encoded_as(member)) is not None for member in members):
        chain.changed = True

    # Keywords scoped to one type join only after the length bounds are moved
    # onto the array or object keyword: a decoded ``minLength`` counts string
    # characters, and as ``minItems`` beside an array it would reject the short
    # lists it lets through.
    scoped, unscoped = _split_scoped(parts)
    merged = _merge_parts(unscoped)
    if merged is None:
        # With no merge there is no sibling to type a bare part, so each takes
        # the form it has on its own. Only then is an empty one dropped: a
        # ``Range(min=-inf)`` renders no keyword, yet stands as a number.
        settled = [standalone(part) for part in parts]
        conflicted = {"allOf": [part for part in settled if part]}
        return _widen_for_ensure_list(conflicted, leading=leading)

    # A scoped keyword that disagrees with the rest moves into an ``allOf`` of
    # its own, and the rest stays on top: there an All around this one can still
    # see the type it carries.
    retargeted = drop_unfit_default(settle_bounds(merged, unscoped))
    merged = _merge_parts([retargeted, *scoped])
    if merged is None:
        branches = [*retargeted.get("allOf", []), *scoped]
        separated = {**retargeted, "allOf": branches}
        return _widen_for_ensure_list(separated, leading=leading)

    # A decoded document with several keywords is an All of its parts, and what
    # was scoped in them stays scoped, so an All around it does not retarget a
    # decoded ``minLength`` it merged.
    if scoped and not leading:
        if not unscoped:
            return TypeScoped(merged)
        scoped_keys = {key for part in scoped for key in part}
        return _PartlyScoped(
            merged,
            ordinary=retargeted,
            scoped=TypeScoped({key: merged[key] for key in scoped_keys}),
        )

    return _widen_for_ensure_list(merged, leading=leading)


class _PartlyScoped(dict[str, Any]):
    """A merged ``All`` that holds both type-scoped and ordinary keywords.

    It renders as one schema, and remembers both sides it was merged from, so an
    ``All`` around it can take it apart again: the ordinary keywords to merge and
    retarget, the scoped ones to leave be. A keyword both sides assert with the
    same value is on both, since each still means its own thing.
    """

    def __init__(
        self, merged: dict[str, Any], *, ordinary: dict[str, Any], scoped: TypeScoped
    ) -> None:
        """Hold the merged schema and the two sides it was merged from."""
        super().__init__(merged)
        self.ordinary = ordinary
        self.scoped = scoped


def _split_scoped(
    parts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split rendered parts into the type-scoped keywords and the ordinary ones."""
    scoped: list[dict[str, Any]] = []
    unscoped: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, TypeScoped):
            scoped.append(part)
        elif isinstance(part, _PartlyScoped):
            scoped.append(part.scoped)
            unscoped.append(part.ordinary)
        else:
            unscoped.append(part)

    return scoped, unscoped


def _merge_parts(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Merge rendered parts into one schema, or None when two disagree on a key."""
    merged: dict[str, Any] = {}
    for part in parts:
        if any(
            not _json_equal(part[key], merged[key])
            for key in part.keys() & merged.keys()
        ):
            return None
        merged.update(part)

    return merged


def _all_part(
    node: Any, *, extra: ExtraPolicy, chain: UniqueChain | None = None
) -> dict[str, Any]:
    """Render one part of an All for the merge, following it in the chain.

    A ``Length``, ``NonEmpty``, ``Range``, ``Clamp`` or ``MultipleOf`` goes in
    bare: a sibling may supply the type, and ``settle_bounds`` types whatever it
    leaves. A ``Unique`` is judged by what the parts before it did to the items (see
    ``UniqueChain``), and a nested ``All`` carries on in the same chain, since it
    is the same pipeline as its parts in place. A ``custom_serializer`` still
    gets the first say, as in ``_convert``, and a described part then renders
    as its description would in its place. A subclass with its own ``__call__``
    never gets here: ``pipeline_parts`` widens it.
    """
    chain = chain if chain is not None else UniqueChain()
    custom = _options().custom
    # A description is only there when the custom hook deferred on the node.
    description = description_of(node)
    if description is not None:
        with describing(node):
            rendered = _all_part(description, extra=extra, chain=chain)
        # The description says what the part hands on, not that it keeps the
        # items it got, so a ``Unique`` after it has no exemption to claim.
        chain.changed = True
        return rendered

    if not (is_bounds_validator(node) or isinstance(node, Unique | All)):
        rendered = _branch(node, extra=extra)
        chain.follow(node)
        return rendered

    override = custom_field(node, custom)
    if override is not None:
        return override

    if isinstance(node, All):
        return _convert_all(node, extra=extra, chain=chain)

    if isinstance(node, Unique):
        if not chain.exempts_unique(custom):
            _imprecise(UNIQUE_REASON)
        return {"type": "array", "uniqueItems": True}

    chain.follow(node)
    return cast("dict[str, Any]", bare_bounds(node, _convert_range))


def _listed_items(node: EnsureList[Any], *, extra: ExtraPolicy) -> dict[str, Any]:
    """Render the list an ``EnsureList(item)`` validates: an array of the item.

    The item is a schema of its own, which a ``Self`` inside it refers to, so it
    is rendered as one scope, as a ``Maybe`` renders what it wraps. The engine
    rebinds the item under the enclosing extra policy, so it renders under it.
    """
    item = hoisted_scope(partial(_branch, node.validator, extra=extra))
    return {"type": "array", "items": item}


def _widen_for_ensure_list(merged: dict[str, Any], *, leading: bool) -> dict[str, Any]:
    """Offer the forms a leading ``EnsureList`` wraps, beside the list itself.

    Only a leading one counts: a later ``EnsureList`` wraps a value the members
    before it already judged unwrapped, which is a different schema and is
    converted like any other part.
    """
    if not leading:
        return merged

    derived = ensure_list_branches(merged, null_is_a_type=True)
    if derived is None:
        # The wrapping accepts values this array alone would reject, so handing
        # the array back would be narrower than the schema. Widening is the
        # contract for what cannot be rendered, and strict mode says so. No
        # branch at all is a different answer: the array already says
        # everything, and nothing was lost.
        return _open("a leading EnsureList over this list")

    # The third element says whether every form could be said precisely, which
    # here it always can: JSON Schema spells "not null", so only OpenAPI 3.0
    # ever has to settle for a branch taking one value too many.
    branches, accepts_null, _exact = derived
    if accepts_null:
        branches = [*branches, {"type": "null"}]
    return {"anyOf": [*branches, merged]} if branches else merged


def _enum(container: Any) -> dict[str, Any]:
    """Render a membership container as an ``enum``, or open when unrepresentable.

    A member with no JSON form (a ``datetime``, an ``Enum``, a ``bytes``) would
    make the emitted enum non-serializable; dropping the constraint to an open
    schema keeps the output valid rather than crashing, since a narrower emission
    is not available.
    """
    values = json_safe(list(ordered_values(container)))
    if values is UNREPRESENTABLE:
        return _open("an enum member with no JSON form")
    return {"enum": values}


def _convert_in(node: In) -> dict[str, Any]:
    """Render an ``In`` as an ``enum``, unless its options widen what it accepts.

    ``fold_case`` and ``space`` normalize the value and the string members before
    comparing, so ``In(["A"], fold_case=True)`` also accepts ``"a"``. An ``enum``
    lists exact values and would reject that spelling. Such an ``In`` widens to
    what is certain: a string when every member is one, anything otherwise. Strict
    mode refuses the widening like any other. Options that cannot matter (no string
    member) keep the exact ``enum``.
    """
    members = ordered_values(node.container)
    if not membership_normalizes_strings(node, members):
        note_cross_type_narrowing(compared_members(node.container, members))
        return _enum(members)

    _open("an In that normalizes the case or spacing of its string members")
    if only_string_members(members):
        return {"type": "string"}

    return {}


def _convert_not_in(node: NotIn) -> dict[str, Any]:
    """Render a ``NotIn`` as a ``not`` over the members a JSON value can equal.

    A member whose JSON form no longer equals it (a tuple rendered as a list, say)
    is left out: the validator accepts that list, so excluding it would reject a
    valid value. Leaving a member out widens, which strict mode refuses.

    What Python equates across types is excluded too: ``NotIn([1])`` rejects
    ``True``, so the ``not`` lists ``true`` beside ``1`` (see
    ``with_cross_type_twins``). A list or a dict with such a twin inside keeps
    only its own form, which lets its twins through, and that is reported.
    """
    members = ordered_values(node.container)
    excluded = members_a_json_value_can_equal(members)
    if len(excluded) != len(members):
        _open("a NotIn member that no JSON value equals")
        if not excluded:
            return {}

    excluded, complete = with_cross_type_twins(excluded)
    if not complete:
        _imprecise("a NotIn member holding a value Python equates across types")

    return {"not": _enum(excluded)}


def _const(value: Any) -> dict[str, Any]:
    """Render an equality target as a ``const``, or open when unrepresentable.

    Null is the one target with a type of its own, and ``{"type": "null"}`` is how
    the bare ``None`` schema and ``Maybe`` already spell it. Spelling it the same
    here keeps the round trip still: the decoder reads either form as one
    validator, and that validator has to render back to one document.
    """
    if value is None:
        return {"type": "null"}
    converted = json_safe(value)
    if converted is UNREPRESENTABLE:
        return _open("a const value with no JSON form")
    return {"const": converted}


def _convert_equality(node: Any) -> dict[str, Any] | None:
    """Render the equality/membership validators as enum/const/not, or None."""
    if isinstance(node, In):
        return _convert_in(node)

    if isinstance(node, NotIn):
        return _convert_not_in(node)

    if isinstance(node, Equal):
        note_cross_type_narrowing([node.target])
        return _const(node.target)

    if isinstance(node, Literal):
        note_cross_type_narrowing([node.lit])
        return _const(node.lit)

    return None


def _convert_constraint(node: Any) -> dict[str, Any] | None:
    """Render a constraint validator, or delegate to the named validators."""
    equality = _convert_equality(node)
    if equality is not None:
        return equality

    bare = bare_bounds(node, _convert_range)
    if bare is not None:
        return standalone(bare)

    if isinstance(node, Match):
        return _convert_match(node)

    temporal = temporal_format(node)
    if temporal is not None:
        return temporal

    # A Unix timestamp on the wire is a number (``FromEpoch`` takes an int or a
    # fractional-second float); the datetime is internal.
    if isinstance(node, FromEpoch):
        return {"type": "number"}

    if isinstance(node, Unique):
        # ``Unique()`` takes any collection, but an array of distinct items is
        # what it is declared for, as ``to_openapi`` renders it. Without an
        # ``All`` around it nothing says what the items are (see ``_all_part``).
        _imprecise(UNIQUE_REASON)
        return {"type": "array", "uniqueItems": True}

    if isinstance(node, Contains):
        return {"contains": _child(node.item)}

    if isinstance(node, ExactSequence):
        return _convert_exact_sequence(node)

    misc = _convert_misc(node)
    if misc is not None:
        return misc

    typed = render_typed(node)
    if typed is not None:
        return typed

    return _convert_named(node)


def _convert_misc(node: Any) -> dict[str, Any] | None:
    """Render the small single-keyword validators, or None if not one."""
    if isinstance(node, Duration | AsTimedelta):
        # ``duration`` is the standard JSON Schema format for an ISO 8601 duration
        # (draft 2019-09 onward), the string these validators accept.
        return string_format("duration")

    return default_to_schema(node)


def _convert_named(node: Any) -> dict[str, Any] | None:
    """Render the identity-comparable string and boolean validators."""
    if getattr(node, "__wrapped__", None) is _BOOLEAN_FUNC:
        return {"type": "boolean"}

    if node is Email:
        return string_format("email")

    if node in (Url, FqdnUrl):
        return string_format("uri")

    if is_one_of(node, _STRING_FUNCS):
        return {"type": "string"}

    return None


def _convert_match(node: Match) -> dict[str, Any]:
    r"""Render a Match as a string, with a JSON Schema ``pattern`` when ECMA-safe.

    JSON Schema patterns are ECMA-262 regular expressions, while ``Match`` holds a
    Python ``re`` pattern (see ``ecma_pattern``). One with no ECMA spelling, like a
    Python-only construct, a ``bytes`` pattern, ``re.IGNORECASE`` or a ``\D`` that
    ECMA reads wider, is dropped, leaving a plain ``{"type": "string"}``: a valid
    document, but wider than the schema, which strict mode refuses.
    """
    source = ecma_pattern(node.pattern, anchor=True)
    if source is None:
        _imprecise(f"the pattern of {node!r}")
        return {"type": "string"}

    return {"type": "string", "pattern": source}


def _convert_range(node: Range | Clamp) -> dict[str, Any]:
    """Render a Range or Clamp as JSON Schema minimum/maximum bounds.

    A ``Clamp`` accepts any number and returns one inside its bounds, so like any
    converter it renders the value worth sending: the range, inclusive (as
    ``to_openapi`` and voluptuous-openapi render it).

    A non-numeric bound (a ``datetime``, say) has no JSON Schema numeric keyword
    and would make the output non-serializable, so such a bound is omitted rather
    than emitted raw: a widening, which strict mode refuses. A ``bool`` bound
    becomes the number it compares as.
    """
    min_included = not isinstance(node, Range) or node.min_included
    max_included = not isinstance(node, Range) or node.max_included
    result: dict[str, Any] = {}
    minimum, maximum, lost = numeric_bounds(node.min, node.max)
    if minimum is not None:
        result["minimum" if min_included else "exclusiveMinimum"] = minimum
    if maximum is not None:
        result["maximum" if max_included else "exclusiveMaximum"] = maximum

    if lost:
        _imprecise(f"a bound with no JSON number form in {node!r}")

    return result


def _convert_positions(validators: Iterable[Any]) -> list[dict[str, Any]]:
    """Render the positions of a fixed-length array, each a scope of its own.

    Every position is validated as a schema in its own right, so a ``Self`` in
    one refers to that position alone, never to a neighbour or the whole array.
    """
    return [hoisted_scope(partial(_child, validator)) for validator in validators]


def _convert_exact_sequence(node: ExactSequence) -> dict[str, Any]:
    """Render an ExactSequence as a fixed-length positional (``prefixItems``) array.

    Each position becomes one entry in ``prefixItems``; ``items: false`` forbids
    extra elements and the matching ``minItems``/``maxItems`` pin the length, so
    the array must have exactly the listed positions.

    An empty sequence has no position to describe, and ``prefixItems`` must hold
    at least one schema, so the keyword is left out. ``items: false`` still closes
    the array, and keeps it closed when a ``Length`` beside it in an ``All``
    rewrites the length keywords.
    """
    prefix = _convert_positions(node.validators)

    document: dict[str, Any] = {
        "type": "array",
        "prefixItems": prefix,
        "items": False,
        "minItems": len(prefix),
        "maxItems": len(prefix),
    }
    if not prefix:
        del document["prefixItems"]

    return document


# How ``to_json_schema`` renders the parts of a node the decoder built (see
# ``DecodedDialect``). A type-scoped keyword compiles its contents under its own
# policy, so the enclosing one stops there.
_JSON_SCHEMA_DIALECT = DecodedDialect(
    name="JSON Schema",
    modern_keywords=True,
    subschema=_child,
    negated=_child,
    scoped=partial(_all_part, extra=PREVENT_EXTRA),
    positions=lambda node: _convert_positions(node.validators),
    # The tail is a schema of its own too, like each position.
    tail=lambda node: _convert_positions([node.tail])[0],
    enum=_enum,
    const=_const,
    number_type=number_type,
    widen=_open,
    imprecise=_imprecise,
)
