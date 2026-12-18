"""Shared pieces for the schema codecs."""

from __future__ import annotations

import contextvars
import datetime as dt
import math
import numbers
import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from functools import cache, partial
from typing import TYPE_CHECKING, Any, TypeGuard, get_args, get_origin
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Generator, Iterable, Iterator

    from probatio._engine import ExtraPolicy
    from probatio.codecs._mapping_keys import MappingKey, MappingKeys
    from probatio.codecs.jsonschema._nodes import _JsonMultipleOf

from probatio._compile import MRO_OF, NAMESPACE_OF
from probatio.codecs._describe import (
    claimed,
    claimed_ahead,
    claimed_on_the_way,
    defined_by_probatio,
    describing,
    describing_all,
    describing_chain,
    description_of,
    encoded_as,
)
from probatio.codecs._mapping_keys import (
    KeyKind,
    literal_any_names,
    resolve_described_key,
    unknown_literal,
)
from probatio.markers import (
    UNDEFINED,
    Extra,
    Forbidden,
    Remove,
    Self,
)
from probatio.schema import PREVENT_EXTRA, REMOVE_EXTRA, Schema
from probatio.validators import (
    ASCII,
    E164,
    IBAN,
    ULID,
    UUID,
    All,
    AllOrNone,
    Alpha,
    Alphanumeric,
    AsDate,
    AsDatetime,
    AsTime,
    AsTimezone,
    AtLeastOne,
    AtMostOne,
    Base64,
    ByteLength,
    Clamp,
    Coerce,
    CreditCard,
    DataURI,
    Date,
    Datetime,
    DefaultTo,
    EndsWith,
    EnsureList,
    ExactlyOne,
    ExactSequence,
    Fqdn,
    FromPercentage,
    Hex,
    HexColor,
    Hostname,
    In,
    IPAddress,
    IPNetwork,
    IPv4Address,
    IPv6Address,
    IsRegex,
    Length,
    MacAddress,
    Maybe,
    Msg,
    MultipleOf,
    NonEmpty,
    NormalizeMacAddress,
    NoWhitespace,
    Percentage,
    Port,
    PrintableASCII,
    Range,
    RequiredIf,
    RequiredWith,
    RequiredWithout,
    Slug,
    SomeOf,
    StartsWith,
    Time,
    TimeZone,
    TimeZoneInfo,
    Union,
)
from probatio.validators import Any as AnyValidator

# Returned from ``json_safe`` for a value with no JSON representation, so the
# caller can omit the offending keyword rather than emit an unserializable dict.
UNREPRESENTABLE = object()


@dataclass
class ExclusiveGroup:
    """The members of an ``Exclusive`` group and how an empty group is judged.

    Shared by the JSON Schema and OpenAPI codecs: an ``Exclusive`` group is
    version-independent (``oneOf``/``not`` exist on both), so both codecs must
    render it identically, and one accumulator here keeps them from drifting.
    """

    # One entry per member, holding the names that satisfy it. A member is
    # usually a literal key, so the names are a single one; a key schema over
    # several literals (``Any("hours", "minutes")``) is still one member, and any
    # of its names satisfies it.
    members: list[list[str]] = field(default_factory=list)
    required: bool = False
    has_default: bool = False


def overridden_base(node: Any) -> type | None:
    """Return the Probatio class whose ``__call__`` ``node`` no longer runs, or None.

    The encoders render a validator by the Probatio class it is an instance of,
    which only describes what it accepts while that class's ``__call__`` is the
    one that runs. A subclass from outside the package that brings its own, or
    gets one from a mixin, decides for itself what it accepts, so it has no known
    rendering. Probatio's own subclasses (``Union``, ``DataclassSchema``, the
    decoder's validators) define ``__call__`` too and keep their rendering.

    So what counts is who wrote the ``__call__`` that runs: the class that defines
    it, found by walking the MRO the way the instance call does and judged by its
    module, the rule ``_SafeValidator`` withdraws its safe flag by. Judging the
    class rather than the function keeps an override decorated with
    ``functools.wraps`` from passing for the original, and reading the class
    dictionaries through ``type``'s own descriptors runs no hook of the class or
    of its metaclass. None means there is
    nothing to widen: Probatio wrote the ``__call__``, or the object is not an
    instance of any Probatio class at all.

    A subclass that changes what it accepts by overriding some other method
    cannot be told apart from its base, and renders as it.
    """
    mro = MRO_OF.__get__(type(node))
    owner = next((cls for cls in mro if "__call__" in NAMESPACE_OF.__get__(cls)), None)
    if owner is None or defined_by_probatio(owner):
        return None

    return next((cls for cls in mro if defined_by_probatio(cls)), None)


def overridden_call(node: Any, base: type) -> str:
    """Describe a subclass with its own ``__call__``, for the report of its widening."""
    return f"{type(node).__name__}, a subclass of {base.__name__} with its own __call__"


def pipeline_parts(  # noqa: PLR0913 - what came before, for the value and its items
    parts: list[Any],
    custom: Any,
    *,
    render: Callable[[Any], dict[str, Any]],
    widen: Callable[[str], dict[str, Any]],
    after_a_part: bool,
    items_described: bool,
) -> list[dict[str, Any]]:
    """Render the parts of an ``All`` in order, up to one whose output is unknown.

    Each part validates what the one before it returned. A subclass with its own
    ``__call__`` renders open, and nobody can say what it returns, so the parts
    after it constrain a value the document never sees: ``All(Wrap(), [int])``
    accepts ``1`` when ``Wrap`` hands it to ``EnsureList``, and ``[int]`` alone
    would reject it. Those parts are left out. The open part reports the
    widening, so leaving them out needs no report of its own.

    A converter that comes after another part ends the pipeline the same way.
    It renders as the form it converts to, which a value may take when the
    converter is the first to see it. After another part, the parts before it
    describe the input and its target describes the output, and no value need
    be both: ``All(str, Coerce(int))`` accepts ``"8080"``, and no string is also
    an integer. A part that starts with a converter (see ``converts_first``)
    after another part is left out with the parts after it, reported as one
    widening. A part that converts later inside it (see ``converts_later``)
    renders as its input, and hands on something else, so the parts after it
    are left out and reported: ``All(All(str, Coerce(int)), int)`` is a string.
    A list or mapping part counts by what it holds, one level down. Only a part
    that rendered as something counts as one before: after an unknown callable,
    taken to hand on what it got, a converter still describes the input.
    ``after_a_part`` says the encoder rendered a part before ``parts`` already,
    so a converter first among them comes after one too. An enclosing ``All``
    counts: a nested ``All`` that sees a value its parts before described is
    rendered with that said (see ``follows_a_part``).

    The items and values a container holds are their own values, with their own
    parts before. Once a part may have said something about them (a list or
    mapping, or anything that is not a type, a bound, or a plain callable), a
    later part whose items or values convert, first or later, is left out the
    same way: ``All([str], [All(All(), Coerce(int))])`` takes ``["8"]``.
    ``items_described`` says the encoder rendered the items already, from a
    leading ``EnsureList`` or a custom answer for it.

    A custom serializer's answer for such a part is the caller's rendering of
    what it does, so the parts after it stay. One for a node on the way to a
    converter (the ``Msg`` around it, the ``All`` holding it, the converter
    itself) is the same: the converter is the caller's to describe. ``render``
    converts any other part and ``widen`` is the encoder's report of a
    widening. A part is judged by what it renders as (see ``encoded_as``), so a
    described part is its description.
    """
    rendered: list[dict[str, Any]] = []
    # Whether a part before rendered something, and whether one may have said
    # something about the items or values, each kept as the parts go by.
    described = after_a_part
    contents_described = items_described
    for index, part in enumerate(parts):
        effective = encoded_as(part)
        base = overridden_base(effective)
        converts_late = (described and converts_first(part)) or (
            contents_described and _converts_in_contents(part)
        )
        contents_described = contents_described or _describes_contents(part)
        if base is None and not converts_late:
            # Asked before rendering, so the custom hook's answers on the way
            # are kept for the rendering instead of asked twice.
            hands_on_converted = index + 1 < len(parts) and converts_later(part)
            with _following(part, described=described):
                rendered.append(render(part))
            described = described or _describes_something(rendered[-1])
            if hands_on_converted:
                rendered.append(widen("a converter after another part of an All"))
                break
            continue

        # Asked here rather than through ``render``, so the hook sees each node
        # on the way to the description once.
        claimed = claimed_on_the_way(part, custom)
        if claimed is not None:
            rendered.append(claimed)
            described = described or _describes_something(claimed)
            continue

        if base is not None:
            rendered.append(widen(overridden_call(effective, base)))
        else:
            rendered.append(widen("a converter after another part of an All"))
        break

    return rendered


# The ``All`` nodes that validate the value a part of an enclosing ``All`` sees,
# when a part before that one rendered something. Such a nested ``All`` starts
# its own pipeline after a part, so a converter first in it is cut there too.
_FOLLOWING: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar(
    "_FOLLOWING", default=frozenset()
)


@contextmanager
def _following(part: Any, *, described: bool) -> Generator[None]:
    """Mark the ``All`` nodes in ``part`` that see its value, while it renders.

    Only when a part before it rendered something; otherwise any marks from an
    enclosing ``All`` are cleared, so they do not reach further down.
    """
    marked = frozenset(_same_value_alls(part)) if described else frozenset()
    token = _FOLLOWING.set(marked)
    try:
        yield
    finally:
        _FOLLOWING.reset(token)


def _same_value_alls(node: Any) -> Iterator[int]:
    """Yield the ids of the ``All`` nodes that validate the same value as ``node``.

    Through descriptions, a ``Msg``, ``Maybe`` or ``Schema``, and the branches
    of an ``Any``, ``Union`` or ``SomeOf``. The parts of an ``All`` are its own
    pipeline's to mark, and the items and values of a container are another
    value.
    """
    description = description_of(node)
    if description is not None:
        with describing(node):
            yield from _same_value_alls(description)
        return

    if isinstance(node, All):
        yield id(node)
        return

    wrapped = _wrapped_validator(node)
    if wrapped is not None:
        yield from _same_value_alls(wrapped)
    elif isinstance(node, AnyValidator | Union | SomeOf):
        for branch in node.validators:
            yield from _same_value_alls(branch)


def follows_a_part(node: All[Any]) -> bool:
    """Whether an ``All`` sees a value an enclosing ``All`` already described.

    An encoder passes it on to ``pipeline_parts`` as ``after_a_part``, so a
    converter first in the nested ``All`` is cut as one after a part would be:
    ``All(str, All(Length(), Coerce(int)))`` takes ``"8"``, which no integer
    rendering would.
    """
    return id(node) in _FOLLOWING.get()


def passing_on_is_exact(
    variable_keys: list[Any], keeping_keys: list[Any], *, open_policy: bool
) -> bool:
    """Whether ``additionalProperties`` says what one passed-on name may hold.

    It describes every undeclared name at once. For a single name that is only
    the same thing when no value schema in it is out of that name's reach.

    With an open extra policy and no key that keeps what it matches, nothing
    rejects the name: a ``Remove`` drops it or passes it on, and the policy takes
    what is left. Otherwise every variable key has to match the name, so that none
    of them is skipped, and at most one may keep it, because a second keeping key
    never gets a name the first one took.
    """
    if open_policy and not keeping_keys:
        return True

    return len(keeping_keys) <= 1 and all(
        map(covers_every_property_name, variable_keys)
    )


# Keywords that describe a property without deciding which values it takes. They
# stay on a property whose value schema is widened.
_PROPERTY_ANNOTATIONS = frozenset({"description", "title", "default", "writeOnly"})


def let_removed_properties_pass_on(  # noqa: PLR0913 - one object, described once
    keys: MappingKeys,
    properties: dict[Any, Any],
    removed: dict[str, dict[str, Any]],
    additional: Any,
    *,
    exact: bool,
    widen: Callable[[str], dict[str, Any]],
) -> None:
    """Finish the properties a ``Remove`` key wrote, now the object is known.

    A ``Remove`` drops the key when its value matches, and passes the key on when
    it does not: to the keys that match by shape, and then to the extra-key
    policy. So the name takes whatever the ``Remove`` takes, plus whatever an
    undeclared property may hold, which is what ``additional`` (the object's
    ``additionalProperties``) says. A named property is not checked against
    ``additionalProperties``, so that half has to be written into the property.

    ``additional`` describes every undeclared name at once, and this is one name.
    ``exact`` says whether that makes no difference: a variable key that does not
    match this name, or a second key behind one that already took it, puts a
    value schema in ``additional`` that the name can never use. Without it the
    property is still written, and reported through ``widen``, the encoder's own
    report of a widening.

    Another ``Any`` key that lists the name is one of the keys it is passed on to
    as well, and its value schema is not in ``additional`` at all. There the
    property is opened, which is a widening, unless that key is a ``Remove`` too
    and everything it passes on in turn is taken anyway. A ``Forbidden`` key of
    names that no other matching key is tried before rejects what it is passed,
    so there the property takes what the ``Remove`` takes and nothing more.

    ``removed`` maps each name to the schema the ``Remove`` wrote for it, a dict
    of its own. A property that is no longer that dict was replaced by a key
    declared later under the same name, and is left alone. What a property says
    about itself (a description, a secret flag) stays on it whatever happens to
    the values it takes.
    """
    kept_by_any: set[str] = set()
    removed_by_any: Counter[str] = Counter()
    for entry in keys.entries:
        if entry.kind is not KeyKind.NAMES:
            continue
        if isinstance(entry.marker, Remove):
            removed_by_any.update(entry.names)
        else:
            kept_by_any.update(entry.names)

    rejected_when_passed_on = _forbidden_before_any_other_key(keys)

    takes_anything = exact and (additional is True or additional == {})

    for name, written in removed.items():
        if properties[name] is not written:
            continue

        described = {
            keyword: value
            for keyword, value in written.items()
            if keyword in _PROPERTY_ANNOTATIONS
        }
        constraint = {
            keyword: value
            for keyword, value in written.items()
            if keyword not in _PROPERTY_ANNOTATIONS
        }
        # An open property already takes everything it could be passed on for.
        if not constraint or name in rejected_when_passed_on:
            continue

        # A literal ``Remove`` wins the property from an ``Any`` key, so every
        # ``Remove`` of names listing it is another key. Otherwise one of them
        # wrote it.
        written_by_any = name not in keys.literal_names
        another_remove = removed_by_any[name] > written_by_any
        if name in kept_by_any or (another_remove and not takes_anything):
            widen("a removed key another Any key also lists")
            properties[name] = described
            continue
        if additional is False:
            continue

        if not exact:
            widen("a removed key beside a variable key that may not take it")
        if additional is True or not additional:
            properties[name] = described
        else:
            properties[name] = {**described, "anyOf": [constraint, additional]}


def _forbidden_before_any_other_key(keys: MappingKeys) -> frozenset[str]:
    """Names a forbidden ``Any`` gets before any other key that matches by shape.

    Whatever is passed on under such a name is rejected, so a ``Remove`` property
    for it takes only what the ``Remove`` takes. An ``Any`` with its own
    ``__call__`` is not one of names: it may match names it does not list.
    """
    forbidden: set[str] = set()
    for entry in keys.entries:
        if isinstance(entry.marker, Forbidden) and entry.kind is KeyKind.NAMES:
            forbidden.update(entry.names)

    return frozenset(forbidden) - keys.handed_elsewhere


def member_present(names: list[str]) -> dict[str, Any]:
    """Match an object carrying at least one of a member's names."""
    if len(names) == 1:
        return {"required": [names[0]]}
    return {"anyOf": [{"required": [name]} for name in names]}


def _both_present(first: list[str], second: list[str]) -> dict[str, Any]:
    """Match an object carrying two members at once.

    Two single-name members are the compact ``{"required": [a, b]}``, which is what
    an ordinary all-literal group has always emitted; only a member covering
    several names needs the ``allOf`` form.
    """
    if len(first) == 1 and len(second) == 1:
        return {"required": [first[0], second[0]]}
    return {"allOf": [member_present(first), member_present(second)]}


def exclusive_constraint(group: ExclusiveGroup) -> dict[str, Any]:
    """Render one ``Exclusive`` group as at-most-one, or exactly-one when required.

    A required group with no default demands exactly one member (``oneOf`` over the
    per-member presence). Otherwise at most one member may appear: the negation
    of any two being present together. Shared so both codecs stay identical.
    """
    members = group.members
    if group.required and not group.has_default:
        return {"oneOf": [member_present(member) for member in members]}
    return at_most_one(members)


def at_most_one(members: list[list[str]]) -> dict[str, Any]:
    """Match an object carrying no two of these members at once.

    The negation of any pair being present together. A lone member can never
    collide with another, so it constrains nothing.
    """
    pairs = [
        (members[i], members[j])
        for i in range(len(members))
        for j in range(i + 1, len(members))
    ]
    return (
        {"not": {"anyOf": [_both_present(one, other) for one, other in pairs]}}
        if pairs
        else {}
    )


def is_one_of(node: Any, known: Container[Any]) -> bool:
    """Say whether this node is one of the known ones, without hashing what cannot be.

    A membership test against a hash-based container raises on an unhashable
    value rather than answering no, and a schema holds whatever its author put
    there. An object defining ``__eq__`` without ``__hash__`` is the common one,
    Home Assistant's selectors among them, and such a value is simply not one of
    these.
    """
    return is_hashable(node) and node in known


def is_hashable(node: Any) -> bool:
    """Say whether ``node``'s class gives it a hash, without hashing it.

    The answer ``isinstance(node, Hashable)`` gives, the first ``__hash__`` up
    the MRO deciding, but read through ``type``'s own descriptors. The ABC reads
    ``__mro__`` through the metaclass, which may hide it or raise, and caches
    the class in a set, which a metaclass making its classes unhashable breaks.
    """
    kind = type(node)
    if type(kind) is type:
        # The common class. ``type`` reads the attribute itself, so no metaclass
        # code runs, and it finds the same ``__hash__`` the walk below would.
        # A ``__hash__`` descriptor may still refuse the read on the class; the
        # walk then looks at the namespaces as they are, the way the ABC does.
        try:
            return kind.__hash__ is not None
        except AttributeError:
            pass

    for klass in MRO_OF.__get__(kind):
        namespace = NAMESPACE_OF.__get__(klass)
        if "__hash__" in namespace:
            return namespace["__hash__"] is not None

    # Every MRO ends in ``object``, which defines ``__hash__``.
    return False  # pragma: no cover


# What an array schema may say that a one-item or empty list can be judged
# against here: the shape of an item, how many there are, and what has to be
# among them. Everything else either asserts something about the list as a
# whole (``const``, ``enum``, ``not``, a counted ``contains``) or describes a
# shape these branches cannot be read off, so it withdraws them rather than
# being ignored. The annotations say nothing about a value at all.
_ENSURE_LIST_READABLE = frozenset(
    {
        "type",
        "items",
        "minItems",
        "maxItems",
        "contains",
        # A list of nought or one items is unique either way.
        "uniqueItems",
        "default",
        "deprecated",
        "description",
        "examples",
        "readOnly",
        "title",
        "writeOnly",
    }
)


def wraps_items(node: Any) -> TypeGuard[EnsureList[Any]]:
    """Whether ``node`` is an ``EnsureList`` holding an item schema.

    That form validates each item, and a lone value as one, so it renders as
    ``All(EnsureList(), [item])`` does. ``EnsureList()`` has no item schema and
    keeps its own rendering.
    """
    return isinstance(node, EnsureList) and node.validator is not UNDEFINED


def ensure_list_branches(
    merged: dict[str, Any], *, null_is_a_type: bool
) -> tuple[list[dict[str, Any]], bool, bool] | None:
    """Say which unwrapped forms a leading ``EnsureList`` also accepts.

    ``All(EnsureList(), [int])`` takes ``5`` and validates ``[5]``, and takes
    ``None`` and validates ``[]``, so a document offering only the array is
    narrower than the schema and rejects input it accepts.

    Each branch stands on its own. The scalar form needs room for a list of
    exactly one and an item a lone value can be: a list is passed through rather
    than wrapped and ``None`` becomes the empty list, so both are ruled out,
    spelled only where the item does not rule them out already. Under
    ``contains`` the one-item list has to carry the sought item itself, so the
    scalar form takes that on as well. The null form needs room for an empty
    list, which ``contains`` never leaves.

    ``null_is_a_type`` says whether the target can spell "not null". OpenAPI 3.0
    cannot: ``nullable`` there modifies a named type rather than being one. The
    branch is still offered there, without the exclusion, since a branch taking
    one value too many is wider than the schema and widening is the contract,
    while leaving it out would be narrower and reject input the schema accepts.
    The caller is told so it can report the imprecision.

    Returns ``(branches, accepts_null, exact)``: the branches to put beside
    ``merged``, whether ``None`` is accepted, which each codec spells its own
    way, and whether all of it could be said precisely. The branches are empty
    when the array says it all. Returns None when they cannot be read off it at
    all and the wrapping is a real loss.
    """
    if not merged:
        # An open document already accepts everything the wrapping takes.
        return [], False, True

    if merged.get("type") != "array" or merged.keys() - _ENSURE_LIST_READABLE:
        return None

    item = merged.get("items", True)
    if isinstance(item, bool):
        # ``items: false`` lets no value be an item, so no lone value survives.
        item = {} if item else None
    elif not isinstance(item, dict):
        return None

    contains = merged.get("contains")
    minimum = merged.get("minItems", 0)
    branches = []

    exact = True
    fits_one = minimum <= 1 <= merged.get("maxItems", 1)
    if fits_one and item is not None and not _only_list_or_null(item):
        scalar, said_it_all = _scalar_branch(
            item, contains, null_is_a_type=null_is_a_type
        )
        exact = said_it_all
        branches.append(scalar)

    return branches, minimum == 0 and contains is None, exact


def _scalar_branch(
    item: dict[str, Any], contains: dict[str, Any] | None, *, null_is_a_type: bool
) -> tuple[dict[str, Any], bool]:
    """Match a lone value ``EnsureList`` would wrap into a one-item list.

    Returns the branch and whether it says the whole truth: a target that cannot
    spell "not null" gets a branch taking that one value too many, which is
    wider than the schema rather than narrower, and the caller reports it.
    """
    without_null = _drop_nullable(item)
    parts: list[dict[str, Any]] = []
    exact = True

    if not _excludes_list_and_null(without_null):
        # A list slipping into this branch would skip the array's own rules, and
        # every target can say "not an array". Only null needs a type to be
        # ruled out, which OpenAPI 3.0 has not, so there the branch takes that
        # one value too many and the caller is told.
        parts.append({"not": {"type": "array"}})
        if null_is_a_type:
            parts.append({"not": {"type": "null"}})
        else:
            exact = False
    if contains is not None:
        parts.append(contains)

    if not parts:
        return without_null, exact
    branch = {"allOf": [without_null, *parts]} if without_null else {"allOf": parts}
    return branch, exact


def _drop_nullable(item: dict[str, Any]) -> dict[str, Any]:
    """Return the item as the non-null half of itself, where that is written.

    OpenAPI 3.0 adds null to a named type with ``nullable``, and the lone value
    is never the null half, so dropping the flag says the rest exactly.
    """
    if not item.get("nullable") or not isinstance(item.get("type"), str):
        return item
    return {key: value for key, value in item.items() if key != "nullable"}


def _excludes_list_and_null(item: dict[str, Any]) -> bool:
    """Say whether this item shape can only be a value worth wrapping.

    OpenAPI 3.0 adds null to a named type with ``nullable``, so a type alone
    does not settle it there.
    """
    if item.get("nullable"):
        return False
    return _every_branch(item, lambda kind: kind not in {"array", "null"})


def _only_list_or_null(item: dict[str, Any]) -> bool:
    """Say whether an item can be nothing a wrap would ever produce.

    A list of lists is reached only by passing a list through, so its scalar
    branch could never match and is left out rather than written down as a
    contradiction.
    """
    return _every_branch(item, lambda kind: kind in {"array", "null"})


def _every_branch(item: dict[str, Any], holds: Callable[[str], bool]) -> bool:
    """Say whether a named type holds for this shape, through any union."""
    kind = item.get("type")
    if isinstance(kind, str):
        return holds(kind)

    for keyword in ("anyOf", "oneOf"):
        branches = item.get(keyword)
        if branches:
            return all(_every_branch(branch, holds) for branch in branches)

    return False


def key_presence_constraint(
    node: Any, *, dependent_required: bool
) -> dict[str, Any] | None:
    """Render AtLeastOne, AtMostOne, ExactlyOne or AllOrNone as object keywords.

    These rules sit beside a mapping schema rather than on one of its keys, so
    without this they left no trace in the rendered document and the result
    accepted combinations the schema rejects, which is the wrong direction for a
    constraint to be lost in.

    Returns None when the node is not one of those rules, or when a key is not a
    plain string and so has no spelling here. The caller then falls back to its
    usual widening, which ``strict=True`` still reports.

    ``dependent_required`` says whether the target understands
    ``dependentRequired``; OpenAPI 3.0 does not, and spells all-or-none out
    instead.
    """
    if not isinstance(node, AtLeastOne | AtMostOne | ExactlyOne | AllOrNone):
        return None

    names = list(node.keys)
    if not all(isinstance(name, str) for name in names):
        return None

    members = [[name] for name in names]

    if isinstance(node, AtLeastOne):
        return member_present(names)

    if isinstance(node, ExactlyOne):
        return {"oneOf": [member_present(member) for member in members]}

    if isinstance(node, AtMostOne):
        return at_most_one(members)

    return _all_or_none_constraint(names, dependent_required=dependent_required)


def conditional_required_constraint(
    node: Any, *, modern_keywords: bool
) -> dict[str, Any] | None:
    """Render RequiredWith, RequiredWithout or RequiredIf as object keywords.

    Like the key-presence rules these sit beside the mapping, and dropping one
    leaves a document that accepts what the schema rejects. An implication is
    spelled ``anyOf: [{not: trigger}, consequence]`` rather than ``if``/``then``,
    because OpenAPI 3.0 has the first and not the second.

    ``modern_keywords`` says whether the target understands ``dependentRequired``
    and ``const``; OpenAPI 3.0 has neither, and spells equality as a one-member
    ``enum`` instead.

    Returns None when the node is not one of those rules, when a key or a
    compared value has no spelling here, or when the rule requires no keys at
    all; the caller then widens as before, which ``strict=True`` still reports.
    """
    if not isinstance(node, RequiredWith | RequiredWithout | RequiredIf):
        return None

    required = _unique_names(node.required)
    if required is None:
        return None

    if isinstance(node, RequiredIf):
        return _required_if_constraint(node, required, modern=modern_keywords)

    triggers = _unique_names(node.triggers)
    if triggers is None:
        return None

    return _trigger_constraint(node, triggers, required, modern=modern_keywords)


def _unique_names(keys: Any) -> list[str] | None:
    """Return the keys as unique names in order, or None if that cannot be done.

    A ``required`` array holds unique strings, and OpenAPI 3.0 wants at least
    one, so a repeated name or an empty list has no document to go in.
    """
    names = list(dict.fromkeys(keys))
    if not names or not all(isinstance(name, str) for name in names):
        return None
    return names


def _trigger_constraint(
    node: RequiredWith | RequiredWithout,
    triggers: list[str],
    required: list[str],
    *,
    modern: bool,
) -> dict[str, Any]:
    """Render a rule driven by a trigger key being present or absent."""
    # With one trigger the two modes say the same thing.
    fires_on_any = node.mode == "any" or len(triggers) == 1

    if isinstance(node, RequiredWithout):
        # An absent trigger fires it, so the escape is the trigger being there:
        # under "any" one present is not enough, every one has to be.
        present = (
            {"required": triggers}
            if fires_on_any
            else {"anyOf": [{"required": [name]} for name in triggers]}
        )
        return {"anyOf": [present, {"required": required}]}

    if fires_on_any and modern:
        return {"dependentRequired": dict.fromkeys(triggers, required)}

    fired = (
        {"anyOf": [{"required": [name]} for name in triggers]}
        if fires_on_any
        else {"required": triggers}
    )
    return {"anyOf": [{"not": fired}, {"required": required}]}


def _required_if_constraint(
    node: RequiredIf, required: list[str], *, modern: bool
) -> dict[str, Any] | None:
    """Render a value-driven rule, or None when a key or value has no spelling."""
    conditions = node.conditions
    if not all(isinstance(name, str) for name in conditions):
        return None

    held = []
    for name, value in conditions.items():
        match = _equality_schema(value, modern=modern)
        if match is None:
            return None
        held.append({"properties": {name: match}, "required": [name]})

    fired = (
        held[0]
        if len(held) == 1
        else {"anyOf" if node.mode == "any" else "allOf": held}
    )
    return {"anyOf": [{"not": fired}, {"required": required}]}


def _equality_schema(value: Any, *, modern: bool) -> dict[str, Any] | None:
    """Match exactly this value, or None when JSON cannot hold it as it compares.

    The rule fires on ``==`` against the decoded document, so a value whose JSON
    form compares unequal to it would make the document fire where Probatio does
    not: ``(1, 2)`` renders as ``[1, 2]``, which the tuple never equals. Such a
    value is reported as unrenderable rather than narrowing the document.
    """
    safe = json_safe(value)
    if safe is UNREPRESENTABLE or safe != value:
        return None
    return {"const": safe} if modern else {"enum": [safe]}


def _all_or_none_constraint(
    names: list[str], *, dependent_required: bool
) -> dict[str, Any]:
    """Say "all of these keys or none" with the keywords the target has."""
    if dependent_required:
        dependent = merge_dependent_required([names])
        return {"dependentRequired": dependent} if dependent else {}

    constraints = _all_or_none([[name] for name in names])
    return {"allOf": constraints} if constraints else {}


def inclusive_constraints(
    groups: Iterable[list[list[str]]],
) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    """Split the ``Inclusive`` groups into a ``dependentRequired`` map and ``allOf``.

    A group whose members are each a single name renders as ``dependentRequired``,
    the idiomatic all-or-none keyword, and a sibling decoder reads it back as an
    ``Inclusive`` group. A group holding a member that covers several names cannot:
    ``dependentRequired`` maps one name to names that must accompany it, and has no
    way to say "if this name is present then at least *one* of those". Such a group
    renders as one implication per member instead, which says the same thing in
    ``allOf`` at the cost of reading less clearly (and of not decoding back).

    Returns the ``(dependentRequired, allOf)`` pair, either of which may be empty.
    """
    simple: list[list[str]] = []
    constraints: list[dict[str, Any]] = []
    for members in groups:
        if all(len(member) == 1 for member in members):
            simple.append([member[0] for member in members])
            continue
        constraints.extend(_all_or_none(members))
    return merge_dependent_required(simple), constraints


def _all_or_none(members: list[list[str]]) -> list[dict[str, Any]]:
    """Say "all of these members or none" as one implication per member.

    Each reads "this member is absent, or every other member is present". Together
    they allow only the empty case and the complete one.
    """
    # A lone member depends on nothing, so it constrains nothing.
    if len(members) < 2:
        return []

    constraints: list[dict[str, Any]] = []
    for index, member in enumerate(members):
        others = [
            member_present(other)
            for position, other in enumerate(members)
            if position != index
        ]
        # A single other member needs no ``allOf`` wrapper around it.
        rest = others[0] if len(others) == 1 else {"allOf": others}
        constraints.append({"anyOf": [{"not": member_present(member)}, rest]})
    return constraints


def merge_dependent_required(groups: Iterable[list[str]]) -> dict[str, list[str]]:
    """Merge multi-member all-or-none groups into one ``dependentRequired`` map.

    Each member requires every other member of its group. Group memberships are
    disjoint, so the merged map's connected components recover the original groups
    on decode. Shared so the JSON Schema and OpenAPI 3.1 encoders cannot drift.
    """
    dependent: dict[str, list[str]] = {}
    for members in groups:
        if len(members) > 1:
            for member in members:
                dependent[member] = [other for other in members if other != member]
    return dependent


def covers_every_property_name(key: Any) -> bool:
    """Whether a mapping's variable key matches every property name it can carry.

    ``Extra`` catches every unmatched key by definition, ``str`` matches every
    JSON property name (they are all strings), and ``object`` matches anything.
    Nothing else can be assumed to.

    Transparent wrappers are unwrapped first. ``Msg`` only swaps the error
    message and ``Schema`` only compiles what it is given, so ``Msg(str, "...")``
    and ``Schema(str)`` match exactly what ``str`` matches; treating either as
    partial would throw away a value schema that is perfectly representable. A
    bare ``Schema`` cannot be a key (it is unhashable), but one wrapped in a
    ``Msg`` can, so the loop handles both rather than either alone.

    The comparison is by identity on purpose. A key validator's ``__eq__`` is
    user code and can answer anything; a false "yes" would keep a value schema
    that rejects what the mapping accepts.

    Shared by both encoders: they ask the same question, and answering it in two
    places is how they drifted apart before.
    """
    # Exact types, not ``isinstance``. A subclass can override ``__call__`` to
    # match far less than what it wraps, and unwrapping one to ``str`` would call
    # it universal and keep a value schema that rejects keys the mapping accepts.
    # ``DataclassSchema`` and ``TypedDictSchema`` are two such subclasses already.
    # A described key matches what its description matches, so it is read as that.
    # A description can wrap its own node (``Msg(f, ...)``), so a wrapper seen
    # twice ends the walk: the key is then the opaque callable it is.
    seen: set[int] = set()
    key = encoded_as(key)
    while type(key) in (Msg, Schema) and id(key) not in seen:
        seen.add(id(key))
        key = encoded_as(key.validator if type(key) is Msg else key.schema)

    return key is Extra or key is str or key is object


def report_unpaired_values(
    values: list[Any],
    *,
    widen: Callable[[str], dict[str, Any]],
) -> None:
    """Report variable-key value schemas that merge without their keys.

    Several variable keys render one ``additionalProperties``, the union of
    their value schemas, and the union forgets which value goes with which key.
    The engine hands each name to the first key that matches it, in its own
    order, and that key's value schema alone decides: a failing value is not
    retried against the next key. So ``{Match("^a"): int, Match("^b"): str}``
    rejects ``{"a": "v"}``, and so does ``{str: object, Match("^a"): int}``,
    where ``Match`` is tried first. The union takes both. That is a widening,
    reported through ``widen``, the encoder's own report.

    Only identical value schemas leave nothing to pair, whatever the keys.
    """
    if len(values) < 2 or all(value == values[0] for value in values):
        return

    widen("variable keys whose value schemas hold for different names")


def property_names_for(
    key_names: list[Any],
    constraining_keys: list[MappingKey],
    *,
    render: Callable[[Any], dict[str, Any]],
    every_name_reaches_them: bool,
    widen: Callable[[str], dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the ``propertyNames`` a mapping's variable keys add up to, or None.

    ``key_names`` are the variable keys themselves and ``constraining_keys`` the
    entries of those still standing that do not cover every name, which ``render`` turns into
    key schemas in the encoder's own spelling. The raw keys answer "does this
    cover every property name": an unrepresentable callable renders ``{}``
    exactly as ``object`` does, and the two want opposite answers.

    The keys are rendered only after that answer. A key with no exact form
    reports itself when rendered, and beside a universal key its constraint is
    moot, so rendering it first would make strict mode refuse a mapping that
    renders exactly.

    ``propertyNames`` constrains *every* property name, so it can only be
    emitted where every name really is constrained, which
    ``every_name_reaches_them`` says. A declared property is matched ahead of the
    variable keys and never sees them, and an open mapping lets an unmatched key
    through with any value at all. Emitting it in either case would reject input
    the mapping accepts, so it is dropped there and the drop reported through
    ``widen``, the encoder's own report of a widening.

    Shared by both encoders, so a key schema one of them keeps is never one the
    other drops without saying so.
    """
    # One universal key means every name is already matched, so there is nothing
    # a key schema could add and nothing to report dropping.
    if any(map(covers_every_property_name, key_names)):
        return None

    key_schemas = []
    for entry in constraining_keys:
        # Rendered with the key's own descriptions in force, as a value's are.
        with describing_all(entry.followed):
            key_schemas.append(render(entry.name))
    combined = _combined_key_schema(key_schemas, widen=widen)
    if combined is not None and not every_name_reaches_them:
        # Its open-schema return is not wanted here, only the strict refusal.
        widen("a key validator that does not constrain every property name")
        return None

    return combined


# Key schemas that constrain nothing. Every JSON object key is a string, so
# ``{"type": "string"}`` accepts them all, exactly like the empty schema.
_ANY_KEY: tuple[dict[str, Any], ...] = ({}, {"type": "string"})


def _combined_key_schema(
    key_schemas: list[dict[str, Any]], *, widen: Callable[[str], dict[str, Any]]
) -> dict[str, Any] | None:
    """Combine the variable-key validators into one key schema, or None.

    None means "no constraint to emit". That covers a mapping with no variable
    key, one whose key accepts everything (so the union does too), and one whose
    key does not match strings, since a JSON property name always is one: a
    coercing key like ``Coerce(int)`` renders as ``{"type": "integer"}``, which
    no property name can satisfy, so emitting it would reject every object the
    schema accepts. The union has to cover every key, so one unrepresentable
    branch drops the whole keyword rather than over-constraining the rest.

    Several restrictive keys ({In([...]): str, Match(...): int}) become an
    ``anyOf``, since the engine accepts a key that matches any one of them.
    That ``anyOf`` is the engine's own union, so it is built here, never read
    back through ``_matches_a_property_name``.
    """
    if not key_schemas or any(key in _ANY_KEY for key in key_schemas):
        return None
    if not all(map(_matches_a_property_name, key_schemas)):
        # A real key constraint with no form here, so it is dropped. That
        # widens, which is what strict mode exists to refuse.
        widen("a key validator that cannot match a property name")
        return None
    if len(key_schemas) == 1:
        return key_schemas[0]
    return {"anyOf": key_schemas}


def _matches_a_property_name(key_schema: dict[str, Any]) -> bool:
    """Whether a rendered key schema can match a string, the only kind of key.

    Every part of the schema has to hold for a property name, not just the first
    one read: a merged ``All`` puts ``type: string`` beside an ``anyOf``, and the
    branches are what decide. A schema that accepts every string (``{}`` or
    ``{"type": "string"}``) matches, as a branch too.

    A combinator is read through, and every branch has to be a property name.
    ``allOf`` holds every branch at once, so one string branch beside
    ``{"type": "integer"}`` describes a key nothing can be, and emitting it would
    reject every object the mapping accepts. A union needs every branch too: a
    branch no property name can satisfy may still stand for names the key accepts
    by converting them (``Any(Coerce(int), Match(...))`` takes ``"1"``), and the
    union would reject those.

    Anything else this cannot read reports False and drops the keyword, which
    widens. Widening is the direction the encoder is allowed to be wrong in.
    """
    if key_schema in _ANY_KEY:
        return True

    understood = False
    if "type" in key_schema:
        if key_schema["type"] != "string":
            return False
        understood = True
    if "enum" in key_schema:
        if not all(isinstance(member, str) for member in key_schema["enum"]):
            return False
        understood = True
    if "const" in key_schema:
        if not isinstance(key_schema["const"], str):
            return False
        understood = True

    # A merged ``All`` renders as ``allOf``, which is how a decoded pattern comes
    # back around on a second trip; without this the constraint would be dropped
    # there and the round trip would quietly widen.
    for combinator in ("allOf", "anyOf", "oneOf"):
        branches = key_schema.get(combinator)
        if not isinstance(branches, list) or not branches:
            continue
        if not all(
            isinstance(branch, dict) and _matches_a_property_name(branch)
            for branch in branches
        ):
            return False
        understood = True

    return understood


def forbid_listed_names(
    entry: MappingKey,
    properties: dict[Any, Any],
    keys: MappingKeys,
    *,
    nothing: Callable[[], Any],
    widen: Callable[[str], dict[str, Any]],
) -> None:
    """Declare the properties a ``Forbidden`` key rejects whatever they hold.

    A key that matches by shape names no property, and declares nothing here;
    ``forbids_every_other_name`` weighs it once every key is known.

    A literal key is looked up before anything else is tried, so it always owns
    its name. An ``Any`` of names is tried in rank order like any shape key, so it
    gets the same treatment as one that keeps its value: a name another key owns
    is left to that key, and a name another key may take first stays open, which
    is reported through ``widen``, the encoder's own report of a widening.

    The canonical names an ``Alias`` claims and the names of the literal keys,
    wherever they are declared, are read off ``keys``, the mapping's
    classification. Both own their name before this key is tried, so
    it is never reported as handed elsewhere. A literal's name still gets the
    rejecting schema here, a placeholder that keeps the property where it was
    declared; the literal key writes its own over it. A ``Remove`` literal is
    among them, and what it passes on is the business of
    ``let_removed_properties_pass_on``.

    ``nothing`` renders the schema no value satisfies, in the encoder's spelling.
    """
    if entry.kind is KeyKind.NAME:
        properties[entry.name] = nothing()
        return

    if entry.kind is not KeyKind.NAMES:
        return

    for listed in entry.names:
        if listed in keys.claimed_names or listed in properties:
            continue
        properties[listed] = (
            widen("a property for a name another key is tried for first")
            if listed in keys.handed_elsewhere and listed not in keys.literal_names
            else nothing()
        )


def forbids_every_other_name(
    keys: MappingKeys, *, closed: bool, widen: Callable[[str], dict[str, Any]]
) -> bool:
    """Whether the mapping's ``Forbidden`` keys that match by shape reject every name.

    Every name the object does not declare, that is, apart from what a ``Remove``
    key takes first. When this is False the ``Forbidden`` keys that match by shape
    are left out of the document: either none of them is ever reached or can
    match a JSON name, which is exact, or they reject some names and not others,
    which no keyword can tell apart. That last case is reported through ``widen``.

    An undeclared name goes to the variable keys in the order the engine tries
    them, and the first one that matches decides. A ``Remove`` comes first and
    only takes a name whose value it accepts, passing the rest on. A ``Forbidden``
    key that matches every name and comes before every key that keeps a value
    rejects whatever reaches it, and so does a closed mapping whose only keys
    after the ``Remove`` keys are ``Forbidden``: what they do not match, the
    extra-key policy rejects. A key that keeps every name it matches ends the
    walk, since nothing after it is reached, and keeps whatever the ``Forbidden``
    keys before it did not match.

    A ``Remove`` that does not match every name accepts its value schema under a
    name it never sees, so beside a rejecting key it is reported as a widening.
    """
    forbids = False
    partial_keeper = False
    partial_remove = False
    kept_by_a_later_key = False
    # The keys that may match an undeclared name, in the order they get it.
    for entry in keys.takers:
        if not may_match_a_name(entry.name):
            continue

        marker = entry.marker
        every_name = covers_every_property_name(entry.name)
        if isinstance(marker, Remove):
            if forbids:
                # Only a looked-up literal comes before a ``Remove``. The name it
                # rejects never reaches the ``Remove``, which no keyword can say.
                widen("a Forbidden key of an unknown name before a Remove key")
            partial_remove = partial_remove or not every_name
            continue
        if isinstance(marker, Forbidden):
            if every_name and not partial_keeper:
                return _rejects_the_rest(partial_remove=partial_remove, widen=widen)
            forbids = True
            continue
        if every_name:
            # What the keys before it did not match, this one keeps.
            kept_by_a_later_key = True
            break
        partial_keeper = True

    if not forbids:
        return False
    if closed and not partial_keeper and not kept_by_a_later_key:
        return _rejects_the_rest(partial_remove=partial_remove, widen=widen)

    widen("a Forbidden key beside another key that matches by shape")
    return False


def _rejects_the_rest(
    *, partial_remove: bool, widen: Callable[[str], dict[str, Any]]
) -> bool:
    """Report a partial ``Remove`` before a rejecting key; every other name is out."""
    if partial_remove:
        widen("a Remove key that does not match every name, before a Forbidden key")
    return True


def may_match_a_name(name: Any) -> bool:
    """Whether a mapping key may match a JSON name the object does not declare.

    A literal key is found by lookup, and an ``Any`` of names matches only names
    the object declares, but a literal of unknown equality may be found under
    any name (see ``unknown_literal``). A plain class other than ``str`` and
    ``object`` matches by ``isinstance``, which a JSON name (always a ``str``)
    never passes, unless it validates itself through ``__probatio_validate__``.
    The class's own type is checked by identity, so no metaclass hook is asked.
    """
    if name is Extra:
        return True
    if not (isinstance(name, type) or callable(name)):
        return unknown_literal(name)
    if literal_any_names(name) is not None:
        return False
    if type(name) is not type or name is str or name is object:
        return True
    return _validates_itself(name)


def _validates_itself(klass: type) -> bool:
    """Whether a plain class key validates through ``__probatio_validate__``.

    The engine uses the hook instead of ``isinstance`` when the class has one, so
    such a key may match a string name. The class dictionaries are read directly,
    so no descriptor or ``__getattr__`` hook runs.
    """
    return any("__probatio_validate__" in vars(base) for base in klass.__mro__)


def either(values: list[dict[str, Any]]) -> Any:
    """Render a name that may hold a value matching any one of ``values``.

    One open value takes everything, which ``additionalProperties`` says as
    ``true``: the empty schema there would read as no schema at all.
    """
    if any(not value for value in values):
        return True
    if len(values) == 1:
        return values[0]
    return {"anyOf": values}


def may_drop_unknown_keys(extra: ExtraPolicy) -> bool:
    """Whether the policy ``extra`` can drop a key its mapping does not declare.

    ``REMOVE_EXTRA`` drops every one. A callable policy decides per key, and any
    key it is asked about may be one it removes.
    """
    return callable(extra) or extra == REMOVE_EXTRA


def policy_sees_a_name(node: dict[Any, Any]) -> bool:
    """Whether some property name can reach the extra-key policy of mapping ``node``.

    A key that catches every name, and is not a ``Remove``, takes every name the
    schema does not declare, so the policy has nothing left to decide. That holds
    for a ``Forbidden`` catch-all too, and with a ``Remove`` before it: a name the
    ``Remove`` passes on goes to the catch-all, not to the policy. A ``Remove``
    that catches every name passes on what its value schema refuses, and that
    does reach the policy. A marker around a key is looked through: it changes
    presence rules, not which names the key matches.
    """
    return not any(
        covers_every_property_name(facets.key) and not isinstance(facets.marker, Remove)
        for facets in (resolve_described_key(key)[0] for key in node)
    )


def drops_keys(node: Any, extra: ExtraPolicy) -> bool:  # noqa: PLR0911 - one per node kind
    """Whether validating with ``node`` under ``extra`` can drop keys from the value.

    ``All`` and ``SomeOf`` hand each part's output on to the next part. A mapping
    compiled under ``REMOVE_EXTRA`` strips the keys it does not declare (and one
    under a callable policy may), so the parts after it validate a value the document never sees. This finds such a
    mapping by walking the schema the way the engine compiles it, never by
    calling a validator.

    ``extra`` is the policy handed on to ``node``. It reaches a bare mapping
    directly, through a sequence or a mapping value, and through a combinator
    or a ``Maybe``, which the engine rebinds under it. A nested ``Schema`` brings
    its own policy, and ``Msg`` and ``ExactSequence`` compile their contents
    under the strict default; a ``REMOVE_EXTRA`` schema inside one still drops.
    A mapping with a key that catches every name, and no ``Remove`` key, has
    no key to drop, though a mapping among its values still can.
    A ``Self`` stands for a scope that may be a mapping under the policy in
    force, so it counts when that policy drops. A described node is its
    description (see ``description_of``).
    """
    description = description_of(node)
    if description is not None:
        with describing(node):
            return drops_keys(description, extra)

    if isinstance(node, Schema):
        return drops_keys(node.schema, node.extra)

    if isinstance(node, dict):
        # A ``Remove`` key drops what it takes whatever the policy, so beside a
        # dropping policy it counts even when the policy itself is never asked.
        if may_drop_unknown_keys(extra) and (
            policy_sees_a_name(node)
            or any(
                isinstance(resolve_described_key(key)[0].marker, Remove) for key in node
            )
        ):
            return True

        return any(drops_keys(value, extra) for value in node.values())

    if isinstance(node, list | tuple | set | frozenset):
        return any(_element_drops_keys(element, extra) for element in node)

    if node is Self:
        return may_drop_unknown_keys(extra)

    if isinstance(node, All | AnyValidator | Union | SomeOf):
        return any(drops_keys(branch, extra) for branch in node.validators)

    if isinstance(node, Maybe) or wraps_items(node):
        return drops_keys(node.validator, extra)

    if isinstance(node, Msg):
        return drops_keys(node.validator, PREVENT_EXTRA)

    if isinstance(node, ExactSequence):
        return any(drops_keys(position, PREVENT_EXTRA) for position in node.validators)

    return False


def first_part_dropping_keys(parts: list[Any], extra: ExtraPolicy) -> int | None:
    """Return where an ``All`` or ``SomeOf`` first hands on a value with keys dropped.

    That is the index of the first part that drops keys (see ``drops_keys``)
    with another part after it, or None when there is none. Every part up to and
    including that one validates the input; the parts after it validate what
    it returned. A part that drops keys but comes last hands its value to
    nothing, so it does not count.
    """
    for index, part in enumerate(parts[:-1]):
        if drops_keys(part, extra):
            return index

    return None


def first_part_reshaping_list(parts: list[Any], *, items_head: bool) -> int | None:
    """Return where an ``All`` first hands on a list it made or thinned out.

    That is the index of the first part, with another part after it, that wraps
    its value in a list (an ``EnsureList``, or an ``All`` holding one) or drops
    items from it (a list schema with a ``Remove`` element), or None when there
    is none. The parts after it validate that list, not the input: ``All(int,
    EnsureList(), Length(min=1))`` takes ``1``, and ``All([Remove(int)],
    Length(max=0))`` takes ``[1]``, both of which a check on the input rejects.

    With ``items_head``, the first part is the ``EnsureList(item)`` the encoders
    read as the head: its wrapping is rendered, so only dropping items counts.
    """
    for index, part in enumerate(parts[:-1]):
        at_head = items_head and index == 0
        if (not at_head and _wraps_in_list(part)) or _drops_items(part):
            return index

    return None


def _describes_something(rendered: dict[str, Any]) -> bool:
    """Whether a rendered part constrains the value at all.

    An empty one does not, except the bounds of a ``Range`` with only an
    infinite end, which still turn every non-number away.
    """
    return bool(rendered) or (isinstance(rendered, RawNumber) and rendered.compares)


def _wrapped_validator(node: Any) -> Any:
    """Return what a ``Msg``, ``Maybe`` or ``Schema`` wraps, or None for anything else.

    A ``Msg`` only swaps the message, a ``Schema`` only wraps its validator, and a
    ``Maybe`` hands on ``None`` as it came, so each converts when what it wraps does.
    """
    if isinstance(node, Msg | Maybe):
        return node.validator

    if isinstance(node, Schema):
        return node.schema

    return None


@dataclass(frozen=True)
class _Contents:
    """The schemas a list or mapping part applies to what it holds.

    ``schemas`` are the item schemas of a list, or the value schemas of a
    mapping. ``single`` says each item or value meets exactly one of them, so
    it runs through that one as through a part of its own. ``renames`` says
    the part may hand on other keys than it took.
    """

    schemas: list[Any]
    single: bool
    renames: bool


def _contents(node: Any) -> _Contents | None:
    """Return what a list or mapping part applies to its items or values, or None.

    A list with one element runs every item through it, so a converter there
    is a converter one level down, and ``All([str], [Coerce(int)])`` is the
    pipeline ``All(str, Coerce(int))`` per item. A list of several elements
    tries them in turn, the way an ``Any`` does. A mapping runs each value
    through the one value schema of the key that took its name. A key that
    converts the name hands on another key than it took.
    """
    if isinstance(node, list | tuple | set | frozenset):
        schemas = [
            element.schema if isinstance(element, Remove) else element
            for element in node
        ]
        return _Contents(schemas, single=len(schemas) == 1, renames=False)

    if isinstance(node, dict):
        # A ``Forbidden`` key refuses the name, so its value is never validated
        # and the encoders never render it.
        facets = [resolve_described_key(key)[0] for key in node]
        kept = [
            (key_facets, value)
            for key_facets, value in zip(facets, node.values(), strict=True)
            if not isinstance(key_facets.marker, Forbidden)
        ]
        return _Contents(
            [value for _key_facets, value in kept],
            single=True,
            renames=any(_renames_keys(key_facets.key) for key_facets, _ in kept),
        )

    return None


def _renames_keys(key: Any) -> bool:
    """Whether a bare mapping key converts the name it takes into another one.

    A literal name or a type converts nothing, and is never offered to the
    custom hook here.
    """
    if isinstance(key, type) or not callable(key):
        return False

    return converts_first(key) or converts_later(key)


def _converts_in_contents(node: Any) -> bool:
    """Whether a list or mapping in ``node``, as it validates the value, converts.

    It looks through what validates the same value (a wrapper, a combinator,
    the parts of an ``All``) to the lists and mappings there, and asks whether
    what they hold converts, first or later (see ``_contents``).
    """
    if claimed_ahead(node):
        return False

    description = description_of(node)
    if description is not None:
        with describing(node):
            return _converts_in_contents(description)

    wrapped = _wrapped_validator(node)
    if wrapped is not None:
        return _converts_in_contents(wrapped)

    if isinstance(node, All | AnyValidator | Union | SomeOf):
        return any(map(_converts_in_contents, node.validators))

    contents = _contents(node)
    if contents is None:
        return False

    return contents.renames or any(
        converts_first(schema) or converts_later(schema) for schema in contents.schemas
    )


def _describes_contents(node: Any) -> bool:  # noqa: PLR0911 - one per node kind
    """Whether a part may say something about the items or values it holds.

    A list or mapping does, and so does anything this cannot read, to be safe:
    a ``Contains``, a ``Unique``, a custom serializer's answer. A type, a
    literal, a bound on the size, or a plain callable (taken to hand on what it
    got) does not. A wrapper or a combinator does when what it holds does.
    """
    if claimed_ahead(node):
        return True

    description = description_of(node)
    if description is not None:
        with describing(node):
            return _describes_contents(description)

    if isinstance(node, type | str | int | float) or node is None:
        return False

    wrapped = _wrapped_validator(node)
    if wrapped is not None:
        return _describes_contents(wrapped)

    if isinstance(node, All | AnyValidator | Union | SomeOf):
        return any(map(_describes_contents, node.validators))

    if is_bounds_validator(node):
        return False

    return not (callable(node) and not defined_by_probatio(type(node)))


def converts_first(node: Any) -> bool:  # noqa: PLR0911 - one per node kind
    """Whether ``node`` may convert the value before anything else checks it.

    That is a ``Coerce``, also inside a ``Msg``, which only swaps the message,
    a ``Schema``, which only wraps it, or a ``Maybe``, which hands on ``None``
    as it came. It is one first in an ``All``, which hands its own first part
    the value, and one in any branch of an ``Any``, ``Union`` or ``SomeOf``,
    which may be the branch that passes. A list or mapping is one when an item
    or value schema in it is, or when a key converts the name (see
    ``_contents``). Such a node renders, at least in part, as the form it
    converts to. A described node is its description. Any other callable is
    taken to hand on the value it got, as the encoders render it:
    ``cv.string`` stays a part like ``str``.

    A node the custom serializer claims converts nothing here: its answer is
    the caller's account of it. Each node on the way is asked about once, and
    the answer kept for its rendering (see ``claimed_ahead``).
    """
    if claimed_ahead(node):
        return False

    description = description_of(node)
    if description is not None:
        with describing(node):
            return converts_first(description)

    if isinstance(node, Coerce):
        return True

    wrapped = _wrapped_validator(node)
    if wrapped is not None:
        return converts_first(wrapped)

    if isinstance(node, AnyValidator | Union | SomeOf):
        return any(converts_first(branch) for branch in node.validators)

    contents = _contents(node)
    if contents is not None:
        return contents.renames or any(map(converts_first, contents.schemas))

    return (
        isinstance(node, All)
        and bool(node.validators)
        and converts_first(node.validators[0])
    )


def converts_later(node: Any) -> bool:  # noqa: PLR0911 - one per node kind
    """Whether what ``node`` hands on may not be what its rendering describes.

    That is an ``All`` with a converter past its first step, at any depth: its
    rendering describes what it takes, and it hands on something else. It is
    also an ``Any``, ``Union`` or ``SomeOf`` with a converter in any branch:
    which branch passes decides the type it hands on, so the parts after it
    see a value of a type nobody can name. A list or mapping is one when the
    schema each item or value runs through is, when a list of several
    elements holds a converter at all, or when a key converts the name. A
    ``Maybe`` is not one by itself: it hands on ``None`` or what its validator
    does. Through a ``Msg``, a ``Maybe``, a ``Schema`` or a description, it is
    what they wrap. Claims count as in ``converts_first``.
    """
    if claimed_ahead(node):
        return False

    description = description_of(node)
    if description is not None:
        with describing(node):
            return converts_later(description)

    wrapped = _wrapped_validator(node)
    if wrapped is not None:
        return converts_later(wrapped)

    if isinstance(node, AnyValidator | Union | SomeOf):
        return any(
            converts_first(branch) or converts_later(branch)
            for branch in node.validators
        )

    contents = _contents(node)
    if contents is not None:
        if contents.renames:
            return True
        if contents.single:
            return any(map(converts_later, contents.schemas))
        return any(
            converts_first(schema) or converts_later(schema)
            for schema in contents.schemas
        )

    if not isinstance(node, All) or not node.validators:
        return False

    head, *rest = node.validators
    return converts_later(head) or any(
        converts_first(part) or converts_later(part) for part in rest
    )


def first_branch_converting(node: SomeOf) -> int | None:
    """Return where a ``SomeOf`` that needs every branch stops describing the input.

    That is the end of the branches its ``allOf`` can keep, or None. Each branch
    that passes hands its output to the next, as the parts of an ``All`` do, so
    a converter ends what the branches describe the same way (see
    ``pipeline_parts``): a branch that starts with one after another branch is
    left out, and a branch that converts later is the last one kept. Under any
    other count it returns None, and a converter renders as its target.

    Call it before rendering the branches: the custom hook's answers on the way
    are kept for that rendering (see ``claimed_ahead``).
    """
    count = len(node.validators)
    if not node.min_valid == node.max_valid == count:
        return None

    for index, branch in enumerate(node.validators):
        if index > 0 and converts_first(branch):
            return index
        if index + 1 < count and converts_later(branch):
            return index + 1

    return None


def _wraps_in_list(node: Any) -> bool:
    """Whether ``node`` hands on its value wrapped by an ``EnsureList``.

    A subclass with its own ``__call__`` may hand on anything; the encoders cut
    after it for that reason, and name it.
    """
    description = description_of(node)
    if description is not None:
        with describing(node):
            return _wraps_in_list(description)

    if isinstance(node, EnsureList):
        return overridden_base(node) is None

    return isinstance(node, All) and any(
        _wraps_in_list(member) for member in node.validators
    )


def _element_drops_keys(element: Any, extra: ExtraPolicy) -> bool:
    """Whether a sequence element can drop keys, read as what it is described as.

    A ``Remove`` element compiles as the schema it wraps, also when an element
    is described as one. The described nodes on the way stay marked while the
    element is walked, so a description that holds its own node finds it opaque.
    """
    resolved = encoded_as(element)
    with describing_chain(element):
        return drops_keys(
            resolved.schema if isinstance(resolved, Remove) else resolved, extra
        )


def _drops_items(node: Any) -> bool:
    """Whether ``node`` hands on a list with the items a ``Remove`` matched dropped."""
    description = description_of(node)
    if description is not None:
        with describing(node):
            return _drops_items(description)

    # An element described as a ``Remove`` drops items the same as one written
    # in place.
    if isinstance(node, EnsureList):
        return overridden_base(node) is None and isinstance(
            encoded_as(node.validator), Remove
        )

    if isinstance(node, list | tuple | set | frozenset):
        return any(isinstance(encoded_as(element), Remove) for element in node)

    return isinstance(node, All) and any(
        _drops_items(member) for member in node.validators
    )


def some_of_as_a_pipeline(
    node: SomeOf,
    branches: list[dict[str, Any]],
    extra: ExtraPolicy,
    *,
    converted: int | None,
    widen: Callable[[str], dict[str, Any]],
) -> dict[str, Any] | None:
    """Render a SomeOf whose branches see a value with keys dropped, or None.

    Each branch that passes hands its output to the next, and one that fails
    hands the value on unchanged. After a branch that drops keys and passes,
    the rest validate a value the document never sees, so a count over them
    says nothing about the input. Two things still hold. The first branch to
    pass saw the input, since nothing before it passed, so "at least one" is
    exactly "some branch accepts the input" and keeps its plain rendering. And
    every branch up to the first one that drops keys sees the input.

    When every branch has to pass, those up to the first that drops keys must
    accept the input, so they render as ``allOf``. Any other count of at least
    one needs some branch to accept the input, which is ``anyOf``. Both are
    wider than the validator, and reported through ``widen``. A count of zero
    has no such bound and is left to the plain rendering, which opens it.

    A converter ends what ``allOf`` can say the same way it ends an ``All``.
    ``converted`` is where, from ``first_branch_converting``: the branches
    before it render, and the rest are left out.
    """
    count = len(branches)
    every = node.min_valid == node.max_valid == count
    cut = first_part_dropping_keys(node.validators, extra)
    if converted is not None and (cut is None or converted <= cut):
        widen("a converter after another branch of a SomeOf")
        return {"allOf": branches[:converted]}

    at_least_one = node.min_valid == 1 and node.max_valid == count
    if cut is None or node.min_valid == 0 or at_least_one:
        return None

    if every:
        widen("the branches of a SomeOf after one that drops keys")
        return {"allOf": branches[: cut + 1]}

    widen("the count of a SomeOf with a branch after one that drops keys")
    return {"anyOf": branches}


# How many renderings so far came out wider than the validator they describe. Only
# ever compared with an earlier reading of itself. It never drops below a reading
# taken before the scope that adjusts it (see ``hoisted_scope``).
_WIDENINGS: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_WIDENINGS", default=0
)


def note_widening() -> None:
    """Record that a rendering accepts more than its validator does.

    A wider document is the allowed direction on its own, but not everywhere:
    ``oneOf`` passes a value only when exactly one branch matches, so a branch
    that got wider can make a second branch match and the whole reject a valid
    value. The renderer of such a construct reads ``widenings`` before and after
    its children to learn whether one of them widened. A renderer that widens
    without calling this is not seen.
    """
    _WIDENINGS.set(_WIDENINGS.get() + 1)


def widenings() -> int:
    """Return the number of widenings recorded so far, to compare across a render."""
    return _WIDENINGS.get()


# How many renderings so far came out narrower than their validator for a named
# reason that a ``not`` or an exactly-one ``oneOf`` turns into a widening: an
# equality across JSON types (``enum: [1]`` turns ``true`` away), or a regex
# construct ECMA-262 reads narrower (its ``\d`` turns ``"٣"`` away). Kept apart
# from the widenings: strict mode reads those, and these are named narrowings it
# lets be.
_POLARITY_NARROWINGS: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_POLARITY_NARROWINGS", default=0
)


def note_cross_type_narrowing(members: Iterable[Any]) -> None:
    """Record an equality rendering whose members Python equates across JSON types.

    ``In([1])`` accepts ``True``, since ``True == 1``, and its ``enum: [1]`` does
    not. On its own that is a narrowing the document is allowed (the value to
    send is ``1``). Under a construct that flips polarity it is not: a ``not``
    then lets ``true`` through, and a ``oneOf`` counts one match where the
    validator saw two. Such a construct compares ``inexact_renderings`` before
    and after its children, the way it would for a widening.

    Only recorded when a member has such a twin the members do not list
    themselves: ``In(["a"])`` and ``In([1, True])`` leave a ``oneOf`` around them
    exact. A list or a dict with a twin inside always counts, since its twins
    are every mix of ``1`` and ``true`` in every place.
    """
    members = list(members)
    listed = {key for member in members if (key := _scalar_key(member)) is not None}
    if any(_twin_unlisted(member, listed) for member in members):
        count_polarity_narrowing()


def _twin_unlisted(member: Any, listed: set[tuple[str, Any]]) -> bool:
    """Whether a member has a twin of another type that ``listed`` does not hold."""
    if isinstance(member, list | dict):
        return has_cross_type_twin(member)

    twin = _scalar_twin(member)
    if twin is None:
        return False

    return twin is _ANY_TWIN or twin not in listed


def count_polarity_narrowing() -> None:
    """Record one named narrowing outright, whatever the members are.

    For a rendering whose narrowing comes from its own form rather than from a
    member: an OpenAPI 3.0 ``type: integer`` beside an enum turns away ``2.0``,
    which ``In([2])`` takes, for every integral member alike, and a ``pattern``
    whose digit class ECMA-262 reads as ASCII only (see ``ecma_pattern``).
    """
    _POLARITY_NARROWINGS.set(_POLARITY_NARROWINGS.get() + 1)


def inexact_renderings() -> tuple[int, int]:
    """Return the widenings and polarity narrowings so far, to compare across a render.

    For the constructs a narrowing turns into a widening: a ``not``, an exactly-one
    ``oneOf``, a ``maxContains``. Anything else reads ``widenings`` alone.
    """
    return _WIDENINGS.get(), _POLARITY_NARROWINGS.get()


def compared_members(container: Any, members: list[Any]) -> list[Any]:
    """Return what ``In`` compares a value with, for each of its members.

    An ``Enum`` class tests a value against its members' values as well
    (``True in Switch`` holds for ``ON = 1``), so there the values are what can
    meet a twin. Any other container compares the members themselves.
    """
    if isinstance(container, type) and issubclass(container, Enum):
        return [member.value for member in members]

    return members


def has_cross_type_twin(member: Any) -> bool:
    """Whether a JSON value of another type equals ``member`` in Python.

    ``True == 1 == 1.0 == Decimal(1)`` and the same for ``False`` and 0, where
    JSON keeps booleans and numbers apart. So a boolean has a twin, a number has
    one when it equals 0 or 1, and a list or a dict has one when anything inside
    does. A number, a string, a list or a dict whose class brings its own
    equality could equal anything, so it counts as having one. Anything else
    (null, a tuple no JSON value equals) has none.

    A list or dict subclass that keeps the builtin equality compares as one, so
    it is read through the builtin methods, which run none of its own code.
    """
    if isinstance(member, list):
        if type(member).__eq__ is not list.__eq__:
            return True

        return any(has_cross_type_twin(item) for item in list.__iter__(member))

    if isinstance(member, dict):
        if type(member).__eq__ is not dict.__eq__:
            return True

        return any(has_cross_type_twin(value) for value in dict.values(member))

    return _scalar_twin(member) is not None


# What ``_scalar_twin`` returns for a number whose class brings its own equality:
# it may equal anything, so its twin cannot be named.
_ANY_TWIN = object()

# What ``_builtin_number`` returns for such a number.
_OWN_EQUALITY = object()


def _scalar_twin(member: Any) -> Any:
    """Key the JSON value of another type that equals ``member``, or None if none does.

    A boolean's twin is its number, and a number equal to 1 or 0 has ``true`` or
    ``false``. The number is compared as its builtin value, so a class that
    changes ``__bool__`` or ``__hash__`` (but not equality) still gets the right
    twin. ``_ANY_TWIN`` when the class compares its own way, a string subclass
    included: it renders as its plain text, but may equal ``True`` all the same.
    """
    if isinstance(member, bool):
        return ("number", int(member))

    if isinstance(member, str):
        return _ANY_TWIN if type(member).__eq__ is not str.__eq__ else None

    number = _builtin_number(member)
    if number is _OWN_EQUALITY:
        return _ANY_TWIN

    if number is None or number not in (0, 1):
        return None

    return ("boolean", number == 1)


def _scalar_key(member: Any) -> tuple[str, Any] | None:
    """Key a JSON scalar by JSON equality, from its builtin value, or None if not one.

    A boolean never matches a number, and ``1``, ``1.0`` and ``Decimal(1)`` are
    one JSON number. Built from the builtin value, so a member whose class drops
    ``__hash__`` still has a key.
    """
    if member is None:
        return ("null", None)

    if isinstance(member, bool):
        return ("boolean", member)

    if isinstance(member, str):
        return (
            ("string", str.__str__(member))
            if type(member).__eq__ is str.__eq__
            else None
        )

    number = _builtin_number(member)
    if number is None or number is _OWN_EQUALITY:
        return None

    return ("number", number)


def _builtin_number(member: Any) -> Any:
    """Return a number member as its builtin ``int``, ``float`` or ``Decimal``.

    ``_OWN_EQUALITY`` when its class compares its own way, None when it is no
    number, or a ``Decimal`` infinity or NaN (a signalling NaN raises on
    comparison, and neither equals 0 or 1).
    """
    if isinstance(member, int):
        own = type(member).__eq__ is not int.__eq__
        return _OWN_EQUALITY if own else int.__int__(member)

    if isinstance(member, float):
        own = type(member).__eq__ is not float.__eq__
        return _OWN_EQUALITY if own else float.__float__(member)

    if isinstance(member, Decimal):
        if type(member).__eq__ is not Decimal.__eq__:
            return _OWN_EQUALITY

        return Decimal(member) if member.is_finite() else None

    return None


# The validators ``from_json_schema`` builds come back out of both encoders. The
# rules below are the parts that do not depend on the encoder: what the decoded
# keyword means, and when re-emitting it would narrow. Each encoder hands in a
# ``DecodedDialect`` that says how it renders a child, how it spells the parts
# its dialect spells differently, and how it reports a widening. One renderer
# per class, here, so the two encoders cannot drift apart on them again.


@dataclass(frozen=True, slots=True)
class DecodedDialect:
    """What one encoder contributes to rendering a node the decoder built."""

    # Named in a widening the dialect cannot avoid ("OpenAPI 3.0").
    name: str
    # Whether the dialect has the JSON Schema 2019-09 array keywords: ``contains``
    # with its counts, ``prefixItems`` and ``items: false``. OpenAPI 3.0 has none.
    modern_keywords: bool
    # A child the engine compiles under its own policy (the item of a
    # ``contains``).
    subschema: Callable[[Any], dict[str, Any]]
    # The subject of a ``not``. Not always ``subschema``: OpenAPI admits null
    # there, so a child that widens doing it opens the negation.
    negated: Callable[[Any], dict[str, Any]]
    # The contents of a type-scoped keyword, rendered as an ``All`` part.
    scoped: Callable[[Any], dict[str, Any]]
    # The positions of a decoded ``prefixItems``, given the node.
    positions: Callable[[Any], list[dict[str, Any]]]
    # What follows those positions, given the node: its ``items`` schema.
    tail: Callable[[Any], dict[str, Any]]
    enum: Callable[[list[Any]], dict[str, Any]]
    const: Callable[[Any], dict[str, Any]]
    # A decoded ``integer`` (``True``) or ``number`` (``False``) type.
    number_type: Callable[[bool], dict[str, Any]]
    widen: Callable[[str], dict[str, Any]]
    imprecise: Callable[[str], None]


type DecodedRenderer = Callable[[Any, DecodedDialect], dict[str, Any]]


def decoded_renderer(node: Any) -> DecodedRenderer | None:
    """Return how to render a node ``from_json_schema`` built, or None if not one.

    Looked up along the class hierarchy, so a subclass renders as the decoder
    class it extends, the way an ``isinstance`` check would have it. Every leaf
    of a caller's schema passes through here, so the walk reads the MRO through
    ``type``'s own descriptor and compares classes by identity: no hook of the
    node's class or metaclass runs, and an unhashable metaclass cannot break it
    (the same care as ``overridden_base``).
    """
    renderers = _decoded_renderers()
    for klass in MRO_OF.__get__(type(node)):
        for decoder_class, renderer in renderers:
            if klass is decoder_class:
                return renderer

    return None


@cache
def _decoded_renderers() -> tuple[tuple[type, DecodedRenderer], ...]:
    """Map each decoder class to its renderer, built on first use.

    The decoder classes live in ``jsonschema._nodes``, which imports this one,
    so importing them here at the top would be circular. By the time an encoder
    renders anything, both modules are loaded.
    """
    from probatio.codecs.jsonschema._nodes import (  # noqa: PLC0415
        _ContainsCount,
        _JsonConst,
        _JsonDateTime,
        _JsonEnum,
        _JsonMultipleOf,
        _JsonNumberType,
        _JsonPattern,
        _JsonPrefixItems,
        _JsonTime,
        _JsonUnique,
        _Not,
        _WhenType,
    )

    return (
        (_WhenType, render_type_scoped),
        (_JsonDateTime, _render_format),
        (_JsonTime, _render_format),
        (_JsonNumberType, _render_number_type),
        (_JsonMultipleOf, _render_multiple_of),
        (_JsonPattern, _render_pattern),
        (_JsonEnum, lambda node, dialect: dialect.enum(node.values)),
        (_JsonConst, lambda node, dialect: dialect.const(node.value)),
        (_JsonUnique, _render_unique),
        (_Not, _render_not),
        (_ContainsCount, _render_contains_count),
        (_JsonPrefixItems, _render_prefix_items),
    )


def render_type_scoped(node: Any, dialect: DecodedDialect) -> dict[str, Any]:
    """Render a typeless keyword as its contents, with the type dropped.

    The wrapper carries "applies only to this JSON type", which is what a JSON
    Schema keyword already means (see ``_type_scoped``). A ``Length`` inside goes
    in bare, as an ``All`` part does: the wrapper already names the one type it
    applies to.
    """
    return _type_scoped(dialect.scoped(node.subschema), node.base)


def _render_format(node: Any, _dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded ``date-time`` or ``time`` back to its format."""
    return string_format(node.__probatio_json_format__)


def _render_number_type(node: Any, dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded JSON-strict ``integer`` or ``number`` back to its type."""
    return dialect.number_type(node.integer)


def number_type(integer: bool) -> dict[str, Any]:  # noqa: FBT001
    """Return the JSON type of a decoded ``integer`` or ``number``."""
    return {"type": "integer" if integer else "number"}


def _render_multiple_of(node: Any, _dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded fractional ``multipleOf`` on its own, which takes a number only.

    As a part of an ``All`` it goes in bare instead, like a ``MultipleOf`` (see
    ``bare_bounds``).
    """
    return {"type": "number", "multipleOf": node.factor}


def _render_unique(_node: Any, _dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded ``uniqueItems``, which passes anything but an array."""
    return {"uniqueItems": True}


def _render_pattern(node: Any, dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded ``pattern`` as it came in, unless only Python reads it.

    The decoded check already searches unanchored and reads the ECMA way, as
    the keyword does, so the source goes back out unchanged. One holding syntax
    only Python reads (``(?i)``) is something no consumer could compile, so it
    is left out, which leaves a plain string.
    """
    if ecma_spells(node.source):
        return {"type": "string", "pattern": node.source}

    dialect.imprecise(f"the pattern of {node!r}")
    return {"type": "string"}


def _render_not(node: Any, dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded ``not`` around its subject (see ``_negation``)."""
    return _negation(partial(dialect.negated, node.subschema), widen=dialect.widen)


def _render_contains_count(node: Any, dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded counted ``contains``, or drop it where there is no keyword.

    The decoder only builds one behind an array check, which carries the type
    on its own, so dropping the check leaves an array of anything.
    """
    if not dialect.modern_keywords:
        return dialect.widen(
            f"a contains on {dialect.name}, which has no contains keyword"
        )

    return _contains_count(
        node.minimum,
        node.maximum,
        partial(dialect.subschema, node.item),
        widen=dialect.widen,
    )


def _render_prefix_items(node: Any, dialect: DecodedDialect) -> dict[str, Any]:
    """Render a decoded ``prefixItems`` with its tail and the length range it allows.

    A closed array (no ``tail``) renders ``items: false``, so ``maxItems`` is
    only needed below the number of positions, and ``minItems`` only above zero:
    the document decodes to the same range. ``prefixItems`` must hold a schema,
    so an empty prefix (only reachable with an impossible range) leaves it out.
    An open array renders its tail as ``items``, left out when it takes
    anything, and whatever bounds it has.

    Without ``prefixItems`` only the length range survives, a closed array's
    ``maxItems`` included, and the per-position types and the tail are reported
    as a loss.
    """
    document: dict[str, Any] = {"type": "array"}
    closed = node.tail is None
    if dialect.modern_keywords:
        if closed:
            document["items"] = False
        elif tail := dialect.tail(node):
            document["items"] = tail

        prefix = dialect.positions(node)
        if prefix:
            document["prefixItems"] = prefix
    elif node.validators or not closed:
        form = "closed prefixItems" if closed else "prefixItems and its tail"
        dialect.widen(f"the per-position types of a {form} on {dialect.name}")

    if node.shortest > 0:
        document["minItems"] = node.shortest
    if node.longest is not None and (
        not closed or node.longest < len(node.validators) or not dialect.modern_keywords
    ):
        document["maxItems"] = node.longest

    return document


# The JSON type each Python type a decoded keyword is scoped to stands for. The
# numeric keywords are scoped to ``(int, float)``, which JSON calls a number.
_JSON_TYPE_OF_SCOPE: dict[Any, str] = {
    str: "string",
    list: "array",
    dict: "object",
    (int, float): "number",
}

# Keywords that hold at the top of a schema whatever the type of the value, so
# they cannot travel as keywords scoped to one type.
_UNSCOPED_KEYWORDS = frozenset(
    {"allOf", "anyOf", "oneOf", "not", "enum", "const", "$ref", "nullable"},
)


class TypeScoped(dict[str, Any]):
    """Keywords decoded from a typeless JSON Schema, scoped to one type of value.

    ``{"minimum": 1}`` constrains numbers and passes everything else, and so does
    the validator ``from_json_schema`` builds for it. A type of its own, so an
    ``All`` merge can keep these apart from the bounds of a ``Length`` or a
    ``Range``, which reject other types and may be retyped or retargeted.
    """


def _type_scoped(
    rendered: dict[str, Any], scope: type | tuple[type, ...]
) -> TypeScoped:
    """Render the contents of a decoded type-scoped keyword for every type of value.

    A JSON Schema keyword like ``pattern`` or ``minimum`` constrains only values of
    its own type, and every other value passes it: ``{"pattern": "x"}`` accepts the
    number 123. The decoder keeps that as a wrapper around the contents, which
    render with the ``type`` they apply to. Dropping that ``type`` gives back the
    keyword as it was written. Keeping it would narrow: ``{"type": "string",
    "pattern": "x"}`` rejects 123.

    That only works while every keyword left is scoped by type itself. A
    combinator, an ``enum`` or a ``not`` holds for any value, so then the
    rendering stays whole and every other type is let past explicitly.
    """
    json_type = _JSON_TYPE_OF_SCOPE[scope]
    if rendered.get("type", json_type) == json_type and not (
        rendered.keys() & _UNSCOPED_KEYWORDS
    ):
        return TypeScoped(
            {key: value for key, value in rendered.items() if key != "type"}
        )

    return TypeScoped({"anyOf": [{"not": {"type": json_type}}, rendered]})


# A ``Length``, ``Range``, ``Clamp`` and ``MultipleOf`` reject every value they
# cannot measure, so their keywords need a type beside them. Alone they bring
# their own. In an ``All`` a sibling may know better (``All(int, Range(...))`` is
# an integer, ``All(list, Length(...))`` counts items), so there they go in bare,
# and the merge settles their type once it knows the rest.

# JSON Schema spells "length" once per sized type: ``minLength`` for a string,
# ``minItems`` for an array, ``minProperties`` for an object. A ``Length`` goes
# in as the string form, and the type the merge learns decides where it lands.
LENGTH_KEYS_BY_TYPE: dict[str, tuple[str, str]] = {
    "array": ("minItems", "maxItems"),
    "object": ("minProperties", "maxProperties"),
}


class RawLength(dict[str, Any]):
    """The bounds of a ``Length`` as one part of an ``All``, still untyped.

    A type of its own so the merge can tell them from a ``custom_serializer``
    answer of the same shape, which is the caller's and stays as it is.
    """


class RawNumber(dict[str, Any]):
    """The bounds of a ``Range``, ``Clamp`` or ``MultipleOf`` in an ``All``, untyped.

    A type of its own for the same reason as ``RawLength``.

    ``compares`` says the validator compares the value with a number, whatever
    keywords survived. An infinite bound on its open end (``Range(min=-inf)``)
    bounds no number and renders no keyword, but the comparison still turns
    every non-number away, so the part still types the schema. Only a validator
    with no bound at all (``Range()``) compares nothing and passes every value.
    """

    def __init__(self, bounds: dict[str, Any], *, compares: bool) -> None:
        """Keep the bounds, and whether the validator compares at all."""
        super().__init__(bounds)
        self.compares = compares or bool(bounds)


# Why a ``uniqueItems`` can be wider than the ``Unique`` it renders.
UNIQUE_REASON = (
    "the item comparison of a Unique, which counts 1 and true as one item and "
    "refuses an array of lists or objects"
)

# The item types a Python ``set`` tells apart the way ``uniqueItems`` does: a
# number never meets a boolean among them, none is unhashable, and none turns
# an item into a different value. ``float`` is not one: it turns an integer into
# a float, and past 2**53 two integers JSON tells apart become one float, which
# ``Unique`` then counts twice.
_SET_ALIKE_ITEM_TYPES = (str, int, bool, type(None))


@dataclass
class UniqueChain:
    """What the parts of an ``All`` that ran so far did to the items.

    ``Unique`` puts the items in a ``set``. There ``1`` and ``True`` are one item
    where JSON sees two, and a list or a dict cannot go in at all where JSON
    compares them, so ``uniqueItems`` accepts arrays ``Unique`` rejects. Unless
    the parts before it in the chain check every item as one plain type and
    change nothing: ``All([str], Unique())``. Judged from the validators, not
    the rendering: ``All([Lower], Unique())`` renders ``items: {type: string}``,
    yet lowercases ``"A"`` and ``"a"`` into duplicates.

    A nested ``All`` runs its parts in the same chain, so it follows them with
    the chain of the ``All`` around it.
    """

    typed: bool = False
    changed: bool = False

    def follow(self, node: Any) -> None:
        """Account for a part that ran: a plain item type, a pure check, or else.

        A part is judged as written. A described callable is never a plain item
        type or a pure check, whatever its description says: the description
        says what it hands on, not that it hands on the items it got.
        """
        if _plain_item_sequence(node):
            self.typed = True
        elif node is not list and not isinstance(node, Length | NonEmpty):
            self.changed = True

    def exempts_unique(self, custom: Any) -> bool:
        """Whether a ``Unique`` here compares the items the way ``uniqueItems`` does.

        A custom serializer may render any part (or the item type in it) its own
        way, so with one the document no longer says what the items are.
        """
        return custom is None and self.typed and not self.changed


def _plain_item_sequence(node: Any) -> bool:
    """Whether ``node`` is a list schema of one plain item type, like ``[str]``.

    A literal ``None`` counts too: ``[None]`` holds only nulls, which Python and
    JSON both count as one item, and it changes nothing.
    """
    if type(node) is not list or len(node) != 1:
        return False

    item = node[0]
    return item is None or any(item is item_type for item_type in _SET_ALIKE_ITEM_TYPES)


def compares_numbers(low: Any, high: Any) -> bool:
    """Whether a range with these bounds compares the value with a number.

    Any numeric bound does, infinite or not: ``Range(min=-inf)`` bounds nothing,
    yet comparing a string or ``None`` with it fails, so only numbers pass. A
    bound of another kind (a ``datetime``, a ``str``) compares values of its
    own kind instead, and says nothing about numbers.
    """
    return any(isinstance(bound, numbers.Real | Decimal) for bound in (low, high))


def length_bounds(node: Length) -> RawLength:
    """Render a ``Length`` as bare string-length bounds."""
    bounds = RawLength()
    if node.min is not None:
        bounds["minLength"] = node.min
    if node.max is not None:
        bounds["maxLength"] = node.max

    return bounds


# The validators ``bare_bounds`` renders. As a part of an ``All`` each goes in
# bare, so a sibling may still supply the type. The decoder's fractional
# ``multipleOf`` does too (see ``is_bounds_validator``).
BOUNDS_VALIDATORS = Length | NonEmpty | Range | Clamp | MultipleOf


@cache
def _decoded_multiple_of() -> type[_JsonMultipleOf]:
    """Return the decoder's fractional ``multipleOf`` class, imported on first use.

    It lives in ``jsonschema._nodes``, which imports this module (see
    ``_decoded_renderers``).
    """
    from probatio.codecs.jsonschema._nodes import _JsonMultipleOf  # noqa: PLC0415

    return _JsonMultipleOf


def is_bounds_validator(node: Any) -> bool:
    """Whether ``bare_bounds`` renders the node, as a part of an ``All`` goes in.

    The ``BOUNDS_VALIDATORS``, and the fractional ``multipleOf`` the decoder
    builds: it turns away every non-number as a ``MultipleOf`` does, so beside
    ``type: integer`` it merges the same way instead of conflicting.
    """
    return isinstance(node, (BOUNDS_VALIDATORS, _decoded_multiple_of()))


def bare_bounds(
    node: Any, range_bounds: Callable[[Range | Clamp], dict[str, Any]]
) -> RawLength | RawNumber | None:
    """Render the keywords of a bounds validator with no type, or None if not one.

    ``range_bounds`` renders the keywords of a ``Range`` or ``Clamp``, the one
    part the dialects spell differently (OpenAPI 3.0 writes an exclusive bound
    as a flag beside the inclusive one).
    """
    if isinstance(node, Range | Clamp):
        return RawNumber(
            range_bounds(node), compares=compares_numbers(node.min, node.max)
        )
    if isinstance(node, MultipleOf):
        return RawNumber({"multipleOf": node.factor}, compares=True)
    if isinstance(node, _decoded_multiple_of()):
        return RawNumber({"multipleOf": node.factor}, compares=True)
    if isinstance(node, Length):
        return length_bounds(node)
    if isinstance(node, NonEmpty):
        # A non-empty string, list or dict, and nothing else: ``Length(min=1)``.
        return RawLength({"minLength": 1})

    return None


def standalone(part: dict[str, Any]) -> dict[str, Any]:
    """Render a bare ``All`` part as it stands when nothing beside it types it.

    A validator that never measures the value passes every one, so that is the
    empty schema: a ``Length`` with no bounds, a ``Range`` that compares nothing.
    Any other part is already whole.
    """
    if isinstance(part, RawNumber):
        return {"type": "number", **part} if part.compares else {}
    if not isinstance(part, RawLength) or not part:
        return part

    return length_branches(part)


def length_branches(bounds: dict[str, Any]) -> dict[str, Any]:
    """Spread string-length bounds over one typed branch per sized JSON type.

    ``Length`` counts strings, arrays and objects alike and rejects anything with
    no length. ``minLength`` is ignored on anything but a string, so one untyped
    keyword would leave the other two types unconstrained and let numbers pass.
    Each sized type gets its own typed branch, with the bounds on that type's
    keyword; a value with no length matches none of them, which is what the
    validator does with it.
    """
    branches: list[dict[str, Any]] = [{"type": "string", **bounds}]
    for json_type, (min_key, max_key) in LENGTH_KEYS_BY_TYPE.items():
        branch: dict[str, Any] = {"type": json_type}
        if "minLength" in bounds:
            branch[min_key] = bounds["minLength"]
        if "maxLength" in bounds:
            branch[max_key] = bounds["maxLength"]
        branches.append(branch)

    return {"anyOf": branches}


def _retarget_length(merged: dict[str, Any], raw_lengths: set[str]) -> dict[str, Any]:
    """Move a merged Length's string-length keys onto the array/object keyword.

    The type decides which keyword. A part that is a reference to a hoisted
    definition carries none of its own, so the definition is asked; the bounds
    stay beside the reference, where they apply to this use alone. Only keys a
    ``RawLength`` part brought move: a ``custom_serializer`` answer means what
    it says.
    """
    typed = merged if "type" in merged else referenced_definition(merged) or merged
    keys = LENGTH_KEYS_BY_TYPE.get(typed.get("type", ""))
    if keys is None:
        return merged

    min_key, max_key = keys
    # A bound the merge already carries (an ``ExactSequence`` pins both) stands
    # beside the one from the ``Length``: the larger minimum and the smaller
    # maximum hold.
    if "minLength" in merged and "minLength" in raw_lengths:
        merged[min_key] = max(merged.pop("minLength"), merged.get(min_key, 0))
    if "maxLength" in merged and "maxLength" in raw_lengths:
        merged[max_key] = min(merged.pop("maxLength"), merged.get(max_key, math.inf))

    return merged


def settle_bounds(
    merged: dict[str, Any], parts: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """Type the bounds a merged ``All`` still carries bare.

    Pass the parts the merge was made from. Only bounds a ``RawNumber`` or
    ``RawLength`` part brought are touched: the same keyword from a
    ``custom_serializer`` answer is the caller's, and may mean to let other
    types through.

    Length bounds beside an array or object type move onto its keyword. Number
    bounds with no ``type`` beside them make the schema a number. That holds
    beside a union too: ``type`` and ``anyOf`` intersect, and the validator
    rejects every non-number the union would let past. Beside a type that is
    not a number they keep a typed branch of their own. Length bounds left on
    anything but a string (no type at all, a union, a type with no length)
    would constrain strings only, so they keep their own typed branches and the
    rest of the merge intersects them.
    """
    parts = list(parts)
    raw_numbers = {key for part in parts if isinstance(part, RawNumber) for key in part}
    raw_lengths = {key for part in parts if isinstance(part, RawLength) for key in part}
    merged = _retarget_length(merged, raw_lengths)

    numbers = merged.keys() & raw_numbers
    # A part that compares types the schema even when none of its bounds is left
    # to say so: ``Range(min=-inf)`` turns every non-number away all the same.
    compares = bool(numbers) or any(
        isinstance(part, RawNumber) and part.compares for part in parts
    )
    if compares and "type" not in merged:
        merged = {"type": "number", **merged}
    elif compares and merged["type"] not in ("number", "integer"):
        # Beside another type (``All(str, Range(...))``) the bounds would only
        # apply to numbers, which that type never is, and let every value of it
        # through. Their own typed branch says what the validator does: nothing
        # passes both.
        number_bounds = {key: merged.pop(key) for key in sorted(numbers)}
        merged = {"allOf": [merged, {"type": "number", **number_bounds}]}

    typed = merged if "type" in merged else referenced_definition(merged) or merged
    if typed.get("type") == "string":
        return merged

    bounds: dict[str, Any] = {
        key: merged.pop(key)
        for key in ("minLength", "maxLength")
        if key in merged and key in raw_lengths
    }
    if not bounds:
        return merged

    branches = length_branches(bounds)
    return {"allOf": [merged, branches]} if merged else branches


def _negation(
    render: Callable[[], dict[str, Any]],
    *,
    widen: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Render a decoded ``not`` around the subschema ``render`` returns.

    A subschema rendered wider than its validator makes the negation narrower
    (``{"not": {}}`` rejects everything), so then the whole negation opens
    instead. Strict mode already refused the inner widening. A subschema with a
    named narrowing, one that turns away a value of another type its validator
    equals (``enum: [1]`` and ``true``) or a ``pattern`` ECMA reads narrower,
    would make the negation let that value through, so it opens too, and that one
    strict mode refuses here.
    """
    before = inexact_renderings()
    negated = render()
    if inexact_renderings() != before:
        return widen("a not whose subschema does not render exactly")

    return {"not": negated}


def _contains_count(
    minimum: int,
    maximum: int | None,
    render_item: Callable[[], dict[str, Any]],
    *,
    widen: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Render a decoded counted ``contains`` with its count bounds.

    ``minContains`` is emitted only when it differs from the spec default of 1,
    and ``maxContains`` only when a bound was set, so a plain ``contains`` round
    trips as a plain ``contains``.

    An item subschema rendered wider than its validator matches more items, which
    a ``minContains`` only makes easier but a ``maxContains`` turns into rejecting
    an array the validator accepts. So ``maxContains`` is then left out: a widening
    on top, which strict mode refuses (as it already did the inner one). An item
    subschema that matches fewer items, by turning away a value of another type
    its validator equals, would let a ``maxContains`` pass one too many, so it is
    left out then as well.
    """
    before = inexact_renderings()
    result: dict[str, Any] = {"contains": render_item()}
    if minimum != 1:
        result["minContains"] = minimum
    if maximum is not None:
        if inexact_renderings() != before:
            widen("a maxContains over an item subschema that does not render exactly")
        else:
            result["maxContains"] = maximum

    return result


@dataclass
class _ScopeFrame:
    """One scope still being rendered that a reference may point into.

    A scope a ``Self`` can be bound to, or the target of a decoded ``$ref``.
    ``name`` stays empty until something refers to the scope, which is how a
    ``Self`` scope nobody refers to renders inline, untouched; a decoded
    reference names its definition up front. ``pending`` counts the references
    met while the scope was still open, each reported as a possible widening
    until it is finished (see ``_render_scope``).
    """

    name: str | None = None
    pending: int = 0


# Where each codec writes the definitions it hoists, as the start of the JSON
# pointer that refers to one.
DEFS_POINTER = "#/$defs/"
COMPONENTS_POINTER = "#/components/schemas/"


@dataclass
class _EncodingState:
    """What one encoding call tracks about the definitions it hoists into ``$defs``.

    ``root_wrappers`` are the objects around the document's schema that add no
    scope of their own (see ``root_wrappers``). ``frames`` is the stack of scopes
    a ``Self`` can be bound to, innermost last, so a ``Self`` is only the
    document root while the stack is empty. ``open_references`` are the decoded
    references whose target is being rendered, keyed on identity: they are no
    scope for a ``Self``, so they stay off that stack.

    The remaining fields serve the definitions rendering: the hoisted
    ``definitions`` by name, what a finished definition was given (``hoisted``,
    keyed on the identity of the ``Schema`` or decoded reference, so one
    instance is one definition: its name, whether rendering it widened, and
    whether it narrowed in a way a ``not`` flips), every name handed out, how
    many generated names were, and how many references to a scope still open
    are counted as widenings (``pending``).

    ``pointer`` is where the definitions live in the finished document: under
    ``$defs`` for JSON Schema, under ``components/schemas`` for OpenAPI, or
    ``None`` when the document has no such place and nothing may be hoisted.
    ``reserved`` are names someone else already holds there, which no
    definition of this call takes. ``renamed`` maps a name given in their place
    to the one it would have had, which ``natural_names`` and ``naturals`` keep
    track of the way ``names`` and ``issued`` do (see ``_definition_name``).
    ``root`` is the document root as a scope of its own, for a document whose
    ``#`` is not the schema (see ``render_self``). ``finish`` is the codec's
    last pass over a definition, run as it is hoisted (see ``_render_scope``).
    """

    root_wrappers: frozenset[int] = frozenset()
    frames: list[_ScopeFrame] = field(default_factory=list)
    open_references: dict[int, _ScopeFrame] = field(default_factory=dict)
    definitions: dict[str, dict[str, Any]] = field(default_factory=dict)
    hoisted: dict[int, tuple[str, bool, bool]] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)
    issued: int = 0
    pending: int = 0
    natural_names: set[str] = field(default_factory=set)
    naturals: int = 0
    pointer: str | None = DEFS_POINTER
    reserved: frozenset[str] = frozenset()
    renamed: dict[str, str] = field(default_factory=dict)
    root: _ScopeFrame | None = None
    finish: Callable[[dict[str, Any]], dict[str, Any]] | None = None


# ``None`` outside an encoding call, which reads as the document root.
_SELF_SCOPE: contextvars.ContextVar[_EncodingState | None] = contextvars.ContextVar(
    "_SELF_SCOPE", default=None
)

# The prefix of the generated definition names: ``schema1``, ``schema2``, in the
# order a definition without a name of its own was first asked for.
_DEFINITION_PREFIX = "schema"

# Where a decoded reference that keeps its name comes from: one definition right
# under one of these. Anything deeper, or elsewhere in the document, has no name
# worth keeping.
_NAMED_POINTER_PREFIXES = ("#/$defs/", "#/definitions/", "#/components/schemas/")

# A name kept from the decoded document has to come back the same way once it is
# written into a reference. These characters need no percent-encoding in a URI
# fragment, so the reference is written with the name as it is and reads back
# the same, and ``~`` and ``/`` only need the escaping a JSON pointer gives
# them. Any other name gets a generated one.
_KEPT_NAME = re.compile(r"[A-Za-z0-9._~/-]+")

# The names OpenAPI allows as a key of ``components/schemas``. A kept name
# outside them (one with a ``/`` or ``~``) gets a generated one there.
_COMPONENT_NAME = re.compile(r"[A-Za-z0-9._-]+")


def root_wrappers(schema: Any) -> frozenset[int]:
    """Identify the wrappers around the encoded schema that share its ``Self``.

    ``Schema(Schema({...}))`` and ``Msg({...}, "text")`` each build their own
    inner schema, and that inner schema is what a ``Self`` below refers to. It
    validates the same document as the outer one, so for the document root they
    are one scope. A subclass counts, the way the encoders unwrap it: a
    ``Schema`` subclass at the top is still the document root.

    A described node renders as its description in its place, so a wrapper it
    is described as is one of these too.
    """
    if description_of(schema) is None and not isinstance(schema, Schema | Msg):
        # The usual root, a bare mapping, which nothing wraps.
        return frozenset()

    wrappers: set[int] = set()
    # Walk the way rendering does: a node whose description is being rendered is
    # taken as written when a cycle of descriptions comes back to it, so a
    # wrapper reached that way is unwrapped, and is a root wrapper too.
    describing: set[int] = set()
    while True:
        if id(schema) not in describing:
            description = description_of(schema)
            if description is not None:
                describing.add(id(schema))
                schema = description
                continue

        # A wrapper the serializer claims renders as its answer, so nothing
        # inside it is reached, and nothing inside it is read. A wrapper that
        # holds itself would never end; the encoder reports that cycle once it
        # recurses into it.
        if (
            not isinstance(schema, Schema | Msg)
            or id(schema) in wrappers
            or claimed(schema)
        ):
            break

        wrappers.add(id(schema))
        schema = schema.schema if isinstance(schema, Schema) else schema.validator

    return frozenset(wrappers)


@contextmanager
def encoding_root(
    schema: Any,
    *,
    pointer: str | None = DEFS_POINTER,
    reserved: Iterable[str] = (),
    finish: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> Generator[_EncodingState]:
    """Mark ``schema`` as the document root for the ``Self`` it contains.

    Each call gets a state of its own, so an encoding started from inside a
    custom serializer neither sees nor disturbs the definitions of the call
    around it. The same goes for what it reports as widened: that is about its
    own document, so the count is put back when it ends.

    ``pointer`` is where the hoisted definitions go, or ``None`` when the
    document has no place for them. Anything other than ``$defs`` sits outside
    the schema, so ``#`` is not the schema there, and the root becomes a scope
    of its own that a ``Self`` at the top is hoisted from. ``reserved`` are the
    names already taken in that place. ``finish`` is run over each definition
    as it is hoisted (see ``_render_scope``).
    """
    state = _EncodingState(
        root_wrappers(schema),
        pointer=pointer,
        reserved=frozenset(reserved),
        root=None if pointer in (None, DEFS_POINTER) else _ScopeFrame(),
        finish=finish,
    )
    token = _SELF_SCOPE.set(state)
    widened = _WIDENINGS.set(_WIDENINGS.get())
    narrowed = _POLARITY_NARROWINGS.set(_POLARITY_NARROWINGS.get())
    try:
        yield state
    finally:
        _POLARITY_NARROWINGS.reset(narrowed)
        _WIDENINGS.reset(widened)
        _SELF_SCOPE.reset(token)


def _is_root_wrapper(state: _EncodingState, node: Any) -> bool:
    """Whether this node is one of the root's own wrappers, entered at the root."""
    return not state.frames and id(node) in state.root_wrappers


def self_is_document_root() -> bool:
    """Whether a ``Self`` here refers to the document root, where ``$ref: "#"`` points."""
    state = _SELF_SCOPE.get()
    return state is None or not state.frames


def can_hoist() -> bool:
    """Whether the document being rendered has a place for hoisted definitions."""
    state = _SELF_SCOPE.get()
    return state is None or state.pointer is not None


def _definition_name(state: _EncodingState, wanted: str | None = None) -> str:
    """Hand out a definition name no other definition in this document has.

    ``wanted`` is taken when it is free, and otherwise gets the first numeric
    suffix that is. Without one, the next generated name that is free. One pool
    for both, since a decoded document may call its own definition ``schema1``.

    A name in ``reserved`` belongs to someone else and is skipped the same way.
    The name the definition would have had without them is remembered in
    ``renamed``: when the definition turns out to be the one already there, the
    finished document uses that one instead (see ``to_openapi``).
    """
    if wanted is not None and state.pointer == COMPONENTS_POINTER:
        # A Components Object takes fewer names than ``$defs`` does.
        wanted = wanted if _COMPONENT_NAME.fullmatch(wanted) else None

    natural = _free_name(wanted, state.naturals + 1, state.natural_names)
    state.natural_names.add(natural)
    if wanted is None:
        state.naturals = _generated_number(natural)

    name = natural
    if natural in state.names or natural in state.reserved:
        name = _free_name(wanted, state.issued + 1, state.names, state.reserved)
        state.renamed[name] = natural
    if wanted is None:
        state.issued = max(state.issued, _generated_number(name))

    state.names.add(name)
    return name


def _free_name(
    wanted: str | None,
    first_number: int,
    taken: set[str],
    reserved: frozenset[str] = frozenset(),
) -> str:
    """Return the first name for ``wanted`` that is neither taken nor reserved.

    Without ``wanted`` the name is generated, counting from ``first_number``, so
    a document with many of them does not try every earlier number again.
    """
    if wanted is None:
        number = first_number
        while (name := f"{_DEFINITION_PREFIX}{number}") in taken or name in reserved:
            number += 1
        return name

    name = wanted
    suffix = 1
    while name in taken or name in reserved:
        suffix += 1
        name = f"{wanted}_{suffix}"
    return name


def _generated_number(name: str) -> int:
    """Return the number in a generated definition name."""
    return int(name.removeprefix(_DEFINITION_PREFIX))


def kept_definition_name(pointer: str) -> str | None:
    """Return the name a decoded reference keeps for its definition, if any.

    A reference to one definition under ``$defs``, ``definitions`` or
    ``components/schemas`` keeps that definition's name, so a round trip keeps
    the names it started with. The name is read the way the decoder resolved
    the pointer: percent-decoded, then unescaped. Anything else, the document
    root or a pointer into a property, has no name of its own, and neither has
    one that would not read back the same once written into a reference (see
    ``_KEPT_NAME``).
    """
    for prefix in _NAMED_POINTER_PREFIXES:
        rest = _pointer_after(pointer, prefix)
        if rest is None:
            continue

        if len(rest) != 1:
            return None

        return rest[0] if _KEPT_NAME.fullmatch(rest[0]) else None

    return None


def _pointer_tokens(ref: Any) -> list[str] | None:
    """Split a local ``$ref`` into its pointer tokens, the way the decoder does.

    The fragment is percent-decoded first, then split, then each token
    unescaped (``~1`` is ``/``, ``~0`` is ``~``), so ``#/%24defs/a~1b`` is the
    tokens ``$defs`` and ``a/b``. ``None`` for anything but a JSON pointer.
    """
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None

    # Decoded before the slash is looked for: ``#%2F$defs/x`` is ``#/$defs/x``.
    fragment = unquote(ref[1:])
    if not fragment.startswith("/"):
        return None

    return [
        token.replace("~1", "/").replace("~0", "~") for token in fragment.split("/")[1:]
    ]


def _pointer_after(ref: Any, prefix: str) -> list[str] | None:
    """Return the tokens of ``ref`` past ``prefix``, or None if it is not under it.

    Both are compared as decoded tokens, so a spelling the decoder reads the
    same way (``#/%24defs/x`` for ``#/$defs/x``) counts the same.
    """
    tokens = _pointer_tokens(ref)
    wanted = _pointer_tokens(prefix.rstrip("/"))
    if tokens is None or wanted is None or tokens[: len(wanted)] != wanted:
        return None

    rest = tokens[len(wanted) :]
    return rest or None


def referenced_definition(schema: dict[str, Any]) -> dict[str, Any] | None:
    """Return the hoisted definition a rendered schema refers to, if it does.

    For a caller that needs to know what stands behind a reference, its type
    above all. ``None`` for anything but a reference to a definition that is
    complete: the root, and a scope still being rendered, cannot answer yet.
    """
    state = _SELF_SCOPE.get()
    ref = schema.get("$ref")
    if state is None or not isinstance(ref, str):
        return None

    prefix = state.pointer
    if prefix is None or not ref.startswith(prefix):
        return None

    name = ref[len(prefix) :].replace("~1", "/").replace("~0", "~")
    return state.definitions.get(name)


def definition_reference(name: str) -> dict[str, Any]:
    """Return the reference to a hoisted definition, its name escaped as a pointer.

    It points where the encoding under way puts its definitions.
    """
    state = _SELF_SCOPE.get()
    prefix = state.pointer if state is not None and state.pointer else DEFS_POINTER
    return {"$ref": prefix + _escaped(name)}


def _escaped(name: str) -> str:
    """Escape a definition name as one JSON pointer segment."""
    return name.replace("~", "~0").replace("/", "~1")


def _reference_name(ref: Any, prefix: str) -> str | None:
    """Return the definition name a ``$ref`` under ``prefix`` points into, or None.

    Read the way the decoder resolves it (see ``_pointer_tokens``). A pointer
    deeper into the definition counts as one into the definition.
    """
    rest = _pointer_after(ref, prefix)
    return None if rest is None else rest[0]


# Keywords whose value is data a document carries, never a schema: a ``$ref``
# inside one is a value someone wrote, which neither keeps a definition nor
# may be renamed. An ``x-`` extension is data as well.
_DATA_KEYWORDS = frozenset({"const", "enum", "default", "example", "examples"})

# Keywords whose value maps names to schemas, so a property called ``enum``
# still holds a schema.
_SCHEMA_MAPS = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"}
)


def _is_data_keyword(key: Any) -> bool:
    """Whether a keyword's value is literal data rather than a schema."""
    return key in _DATA_KEYWORDS or (isinstance(key, str) and key.startswith("x-"))


def _schema_children(node: dict[str, Any]) -> Iterator[Any]:
    """Yield what a schema object holds that may be or hold a schema.

    Everything but the literal data (see ``_DATA_KEYWORDS``). A keyword nobody
    knows is walked like a schema: a definition it refers to is better kept
    than left dangling.
    """
    for key, value in node.items():
        if _is_data_keyword(key):
            continue

        if key in _SCHEMA_MAPS and isinstance(value, dict):
            yield from value.values()
        elif isinstance(value, list):
            yield from value
        else:
            yield value


def _refer_to_open_scope(state: _EncodingState, frame: _ScopeFrame) -> dict[str, Any]:
    """Refer to a scope that is still being rendered, naming it if it has no name.

    Whether that scope comes out exact is not known here: something later in it
    may widen. A construct that needs exact branches, an exactly-one ``SomeOf``,
    has to decide now, so the reference is reported as a possible widening.
    ``_render_scope`` takes that back once the scope is finished and its real
    answer is known.
    """
    note_widening()
    frame.pending += 1
    state.pending += 1
    if frame.name is None:
        frame.name = _definition_name(state)

    return definition_reference(frame.name)


def _replay_definition(state: _EncodingState, key: int) -> dict[str, Any] | None:
    """Refer to a finished definition again, or None if ``key`` has none yet.

    The definition is not rendered again, so what its rendering reported is: a
    construct around this use has to learn that it widened, or that it narrowed
    in a way a ``not`` flips.
    """
    if key not in state.hoisted:
        return None

    name, widened, narrowed = state.hoisted[key]
    if widened:
        note_widening()
    if narrowed:
        count_polarity_narrowing()

    return definition_reference(name)


def _render_scope(
    state: _EncodingState,
    frame: _ScopeFrame,
    render: Callable[[], dict[str, Any]],
    key: int | None,
) -> dict[str, Any]:
    """Render a scope's body, and hoist it into its definition when it has a name.

    The one place a definition is finished, for a ``Self`` scope and a decoded
    reference alike. ``key`` is what a later use finds the definition by, or
    None when each occurrence of the scope gets a definition of its own.
    """
    widened_before = widenings()
    narrowed_before = _POLARITY_NARROWINGS.get()
    pending_before = state.pending
    body = render()
    if frame.name is None:
        return body

    if state.finish is not None:
        # A pass the codec otherwise runs over the finished document can widen
        # the body (OpenAPI 3.0 admitting null). Behind a reference nothing
        # around it would see that, so it runs here, where it still counts.
        body = state.finish(body)

    # The references made inside the body to a scope still open were each counted
    # as a widening. Those to this scope are settled now it is finished, so what
    # is left once all of them are set aside is what really widened. Those to a
    # scope around this one (a decoded reference can point back past it) stay
    # counted until that scope finishes and settles them itself.
    unsettled = state.pending - pending_before
    outer = unsettled - frame.pending
    widened = widenings() - widened_before - unsettled > 0
    state.pending -= frame.pending
    _WIDENINGS.set(widened_before + int(widened) + outer)

    state.definitions[frame.name] = body
    if key is not None:
        # A definition that refers to a scope around it, still open, is only as
        # exact as that scope, which nobody knows yet. A later use counts it as
        # widened, the side that never makes a construct around it narrower.
        narrowed = _POLARITY_NARROWINGS.get() != narrowed_before
        state.hoisted[key] = (frame.name, widened or outer > 0, narrowed)

    return definition_reference(frame.name)


def render_self() -> dict[str, Any]:
    """Render a ``Self`` as a reference to the schema it is bound to.

    At the document root that is ``#``, unless the document around the schema
    is not the schema itself (see ``encoding_root``): then the root is hoisted
    too. Inside a scope it is the definition that scope is hoisted into, which
    the scope gets the first time a ``Self`` asks.

    The schema referred to is still being rendered, so the reference is reported
    as a possible widening (see ``_refer_to_open_scope``). The root is never
    finished while anything is rendered, so there the report stands.
    """
    state = _SELF_SCOPE.get()
    if state is not None and state.frames:
        return _refer_to_open_scope(state, state.frames[-1])

    if state is not None and state.root is not None:
        # ``#`` is the document around the schema here, an OpenAPI document
        # say, so the root is hoisted like any other scope.
        return _refer_to_open_scope(state, state.root)

    note_widening()
    return {"$ref": "#"}


def hoisted_scope(
    render: Callable[[], dict[str, Any]], node: Any = None
) -> dict[str, Any]:
    """Run the body of a scope, hoisting it into a definition when a ``Self`` uses it.

    A scope nobody refers to is just its body. One a ``Self`` was bound to moves
    into the definitions and renders in place as a reference to it. ``node`` is
    the scope's own object when it has one: a ``Schema`` renders the same wherever
    it stands, so one instance that already holds a definition is referenced again
    rather than rendered and stored a second time. Other kinds of scope depend on
    what surrounds them, so each occurrence gets a definition of its own.
    """
    state = _SELF_SCOPE.get() or _EncodingState()
    if node is not None and _is_root_wrapper(state, node):
        return render()

    key = id(node) if isinstance(node, Schema) else None
    if key is not None:
        replayed = _replay_definition(state, key)
        if replayed is not None:
            return replayed

    frame = _ScopeFrame()
    state.frames.append(frame)
    try:
        return _render_scope(state, frame, render, key)
    finally:
        state.frames.pop()


def hoisted_reference(
    target: object, pointer: str, render: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Render a decoded ``$ref`` as a reference to its target, hoisted into ``$defs``.

    Always hoisted, never inlined, recursive or not: a chain of references each
    used twice would double with every link, and a decoded document may be
    untrusted. ``target`` is the decoder's placeholder for the reference, and one
    placeholder is one definition, so a later use only refers to it again. A use
    met while the target is still being rendered is a recursion, and counts as a
    possible widening the way a ``Self`` does. The definition keeps the name it
    had in the decoded document where ``pointer`` gives one.

    The target is no scope for a ``Self``: the decoder never builds one, and one
    around the reference keeps its binding.
    """
    state = _SELF_SCOPE.get() or _EncodingState()
    key = id(target)
    replayed = _replay_definition(state, key)
    if replayed is not None:
        return replayed

    frame = state.open_references.get(key)
    if frame is not None:
        return _refer_to_open_scope(state, frame)

    frame = _ScopeFrame(name=_definition_name(state, kept_definition_name(pointer)))
    state.open_references[key] = frame
    try:
        return _render_scope(state, frame, render, key)
    finally:
        del state.open_references[key]


def hoisted_root(state: _EncodingState, body: dict[str, Any]) -> dict[str, Any]:
    """Finish the document root, hoisted into a definition when a ``Self`` asked.

    Only a document whose ``#`` is not the schema hoists its root (see
    ``render_self``). It then renders as a reference to that definition, like
    any other scope a ``Self`` refers to. Called before the encoding ends, while
    ``state`` is still the active one.
    """
    if state.root is None or state.root.name is None:
        return body

    state.definitions[state.root.name] = body
    return definition_reference(state.root.name)


def renamed_references(node: Any, renames: dict[str, str], prefix: str) -> Any:
    """Return a copy of a rendered document with its references renamed.

    A reference counts when it points into a renamed definition the way the
    decoder would read it (see ``_pointer_after``): spelled with percent
    escapes, say, or pointing deeper into the definition. The part after the
    name is kept. The names being renamed are ones the encoder made up, so no
    other reference can mean them.
    """
    if not renames:
        return node

    return _rename(node, renames, prefix)


def _rename(node: Any, renames: dict[str, str], prefix: str) -> Any:
    """Rewrite every ``$ref`` into a renamed definition where ``node`` holds a schema.

    Literal data is copied as it is (see ``_schema_children``): an ``enum``
    member that looks like a reference is a value, and renaming it would
    change which values the enum takes.
    """
    if not isinstance(node, dict):
        return node

    result: dict[str, Any] = {}
    for key, value in node.items():
        if _is_data_keyword(key):
            result[key] = value
        elif key in _SCHEMA_MAPS and isinstance(value, dict):
            result[key] = {
                name: _rename(child, renames, prefix) for name, child in value.items()
            }
        elif isinstance(value, list):
            result[key] = [_rename(item, renames, prefix) for item in value]
        else:
            result[key] = _rename(value, renames, prefix)

    rest = _pointer_after(result.get("$ref"), prefix)
    if rest is not None and rest[0] in renames:
        # Written back escaped as the pointer needs it, then percent-encoded
        # where the decoder would otherwise read a token differently.
        tokens = [renames[rest[0]], *rest[1:]]
        result["$ref"] = prefix + "/".join(
            quote(_escaped(token), safe=_POINTER_SAFE) for token in tokens
        )
    return result


# What a pointer token may hold unencoded in a ``$ref``'s fragment: everything
# RFC 3986 allows there except ``%``, which the decoder would read as an escape.
_POINTER_SAFE = "~!$&'()*+,;=:@-._"


def same_up_to_references(
    ours: Any,
    theirs: Any,
    prefix: str,
    pairs: Container[tuple[str, str]],
    names: Container[str],
) -> bool:
    """Whether a rendered schema says what another one says, its references aside.

    Where ``ours`` refers to one of ``names``, ``theirs`` has to refer to an
    entry ``pairs`` pairs that name with. Everything else, the literal data
    above all, has to be equal as JSON.
    """
    # ``jsonschema._nodes`` imports this module, see ``_decoded_renderers``.
    from probatio.codecs.jsonschema._nodes import _json_equal  # noqa: PLC0415

    def same(mine: Any, other: Any) -> bool:
        """Compare one level, and what it holds."""
        if isinstance(mine, list) and isinstance(other, list):
            return len(mine) == len(other) and all(map(same, mine, other))

        if not isinstance(mine, dict) or not isinstance(other, dict):
            return _json_equal(mine, other)

        if mine.keys() != other.keys():
            return False

        return all(same_keyword(key, value, other[key]) for key, value in mine.items())

    def same_keyword(key: Any, value: Any, other: Any) -> bool:
        """Compare what one keyword holds on both sides."""
        if _is_data_keyword(key):
            return _json_equal(value, other)

        # A reference into one of ``names``, deeper pointers included: the
        # other side has to point the same way into the entry it is paired with.
        mine = _pointer_after(value, prefix) if key == "$ref" else None
        if mine is not None and mine[0] in names:
            theirs = _pointer_after(other, prefix)
            return (
                theirs is not None
                and theirs[1:] == mine[1:]
                and (mine[0], theirs[0]) in pairs
            )

        if key in _SCHEMA_MAPS and isinstance(value, dict):
            return (
                isinstance(other, dict)
                and value.keys() == other.keys()
                and all(
                    same(child, other[child_name])
                    for child_name, child in value.items()
                )
            )

        return same(value, other)

    return same(ours, theirs)


def referenced_names(node: Any, prefix: str) -> set[str]:
    """Return the definition names the ``$ref`` values in ``node`` point at.

    Only references under ``prefix`` count, and a reference is not followed
    into what it names. Only the schemas in ``node`` are walked: a ``$ref``
    inside literal data is a value, not a reference (see ``_schema_children``).
    """
    names: set[str] = set()
    seen: set[int] = set()
    pending: list[Any] = [node]
    while pending:
        current = pending.pop()
        if not isinstance(current, dict) or id(current) in seen:
            continue

        # A caller's own definitions may be any Python object, a dict that
        # holds itself included, so each one is visited once.
        seen.add(id(current))
        pending.extend(_schema_children(current))
        name = _reference_name(current.get("$ref"), prefix)
        if name is not None:
            names.add(name)

    return names


def reachable_definitions(
    document: Any,
    definitions: dict[str, Any],
    prefix: str,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep the hoisted definitions the document still refers to, directly or not.

    A definition is hoisted the moment its reference is rendered. When the
    construct around that reference is opened afterwards (a ``not`` whose
    contents widened, say), nothing refers to the definition any more. Left in,
    it is noise, and a document decoded and encoded again would lose it, so the
    two would never agree.

    The walk starts at the document and follows each reference under ``prefix``
    into the definition it names. It follows them through ``existing`` too, the
    definitions the caller already had, which are never dropped themselves.

    With nothing hoisted there is nothing to drop, and the walk over the whole
    document is skipped: that is most schemas, and the walk is what they would
    pay for it.
    """
    if not definitions:
        return definitions

    existing = existing or {}
    reached: set[str] = set()
    pending = referenced_names(document, prefix)
    while pending:
        name = pending.pop()
        if name in reached:
            continue

        reached.add(name)
        if name in definitions:
            pending |= referenced_names(definitions[name], prefix)
        elif name in existing:
            pending |= referenced_names(existing[name], prefix)

    return {name: body for name, body in definitions.items() if name in reached}


def membership_normalizes_strings(node: In, members: list[Any]) -> bool:
    """Whether an ``In``'s options change which strings it accepts.

    ``fold_case`` and ``space`` rewrite the value and every string member before
    they are compared, so a string member stands for a family of spellings that no
    ``enum`` can list. A member that is not a string is compared as it is, so the
    options only matter when at least one member is a string.

    ``members`` is the container listed once by the caller: a container can be an
    iterator, which a second listing would find empty.
    """
    if not node.fold_case and node.space is None:
        return False

    return any(isinstance(member, str) for member in members)


def only_string_members(members: list[Any]) -> bool:
    """Whether every member is a string (an empty list has none)."""
    return bool(members) and all(isinstance(member, str) for member in members)


def members_a_json_value_can_equal(members: list[Any]) -> list[Any]:
    """Keep the members that compare to a JSON value the way their JSON form does.

    For the members a ``NotIn`` excludes. Rendering a tuple gives a list, a
    ``datetime`` a string, a plain ``Enum`` member its value, and none of those
    equals the member, so the validator accepts the very value the document would
    exclude. Leaving such a member out of the ``not`` only widens it, which is the
    safe direction, where keeping it rejects a value that is valid.
    """
    return [member for member in members if _compares_like_its_json_form(member)]


def with_cross_type_twins(members: list[Any]) -> tuple[list[Any], bool]:
    """Add the JSON values of another type that Python equates with the members.

    For the members a ``NotIn`` excludes, each already one a JSON value can equal
    (see ``members_a_json_value_can_equal``). ``NotIn([1])`` rejects ``True``
    too, and the document has to exclude ``true`` alongside ``1`` to say so: a
    ``1`` or a ``1.0`` brings ``true``, a ``0`` brings ``false``, and the other
    way round a boolean brings its number. JSON compares numbers by value, so
    ``1`` excludes ``1.0`` as well.

    A list or a dict with a twin inside has too many to list (every mix of
    ``1`` and ``true`` in every place), so it stays as it is. The second value
    says whether every member was covered, which the caller reports otherwise.
    """
    listed = {key for member in members if (key := _scalar_key(member)) is not None}
    expanded: list[Any] = []
    complete = True
    for member in members:
        expanded.append(member)
        if isinstance(member, list | dict):
            complete = complete and not has_cross_type_twin(member)
            continue

        # Every member compares with the builtin equality already (see
        # ``members_a_json_value_can_equal``), so its twin has a name.
        twin = _scalar_twin(member)
        if twin is not None and twin not in listed:
            listed.add(twin)
            expanded.append(twin[1])

    return expanded, complete


def _compares_like_its_json_form(member: Any) -> bool:  # noqa: PLR0911 - one per kind
    """Whether a JSON value equals ``member`` exactly when it equals its JSON form.

    Decided from the type alone, without comparing anything, so no ``__eq__`` of a
    member runs here. A scalar qualifies when its class still compares with the
    builtin's own ``__eq__``: a ``StrEnum`` member does, a subclass that defines
    its own equality does not. A ``Decimal`` qualifies when the float it renders
    as holds it exactly, which only the builtin comparison decides. A list or a
    dict qualifies when it is exactly that type and everything in it qualifies; a
    tuple never equals the list it renders as.
    """
    if member is None or type(member) is bool:
        return True

    if isinstance(member, float):
        # JSON has no spelling for a NaN or an infinity.
        return type(member).__eq__ is float.__eq__ and math.isfinite(member)

    if isinstance(member, Decimal):
        return _decimal_is_its_float(member)

    for scalar in (str, int):
        if isinstance(member, scalar):
            return type(member).__eq__ is scalar.__eq__

    if type(member) is list:
        return all(_compares_like_its_json_form(item) for item in member)

    if type(member) is dict:
        return all(
            type(key) is str and _compares_like_its_json_form(value)
            for key, value in member.items()
        )

    return False


def _decimal_is_its_float(member: Decimal) -> bool:
    """Whether a ``Decimal`` equals the float it renders as, by builtin comparison.

    A JSON value equals the rendered float, so it equals the ``Decimal`` only
    when the float holds it exactly: ``Decimal("1")`` does, ``Decimal("0.1")``
    does not. ``is_finite`` comes first, since a signalling NaN raises.
    """
    if type(member).__eq__ is not Decimal.__eq__ or not member.is_finite():
        return False

    as_float = Decimal.__float__(member)
    return math.isfinite(as_float) and Decimal.__eq__(member, as_float)


# Flags a pattern can switch on with a group, like ``(?i)`` or ``(?s:...)``,
# including the scoped ``(?-i:...)`` form that switches one off.
INLINE_REGEX_FLAGS = r"\(\?[aiLmsux]+[:)]|\(\?[aiLmsux]*-[aiLmsux]+:"

# Flags that change what a pattern matches compared to the same source read as a
# plain ECMA-262 pattern, which is what JSON Schema and OpenAPI mean by ``pattern``:
#
# - IGNORECASE: ECMA is case sensitive without its own ``i`` flag.
# - VERBOSE: whitespace and ``#`` comments in the source are ignored.
# - DOTALL: ``.`` also matches a line break, which it never does in ECMA.
# - MULTILINE: ``^`` and ``$`` also match at each line break.
# - LOCALE: bytes patterns only, and those have no document form at all.
#
# UNICODE is left out on purpose: every ``str`` pattern carries it. ASCII is
# handled with the escapes it changes (see ``_ecma_drift``), since it makes
# ``\w``, ``\d`` and ``\b`` read exactly as ECMA reads them.
_MEANING_CHANGING_FLAGS = (
    re.IGNORECASE | re.VERBOSE | re.DOTALL | re.MULTILINE | re.LOCALE
)


def ecma_spells(source: str) -> bool:
    """Whether a decoded ``pattern`` uses only syntax ECMA-262 reads.

    The decoder compiles a ``pattern`` with Python's ``re``, which takes syntax
    no ECMA consumer can compile, like ``(?i)``. Such a pattern cannot go back
    out as it came in.
    """
    return not _PYTHON_ONLY_REGEX.search(source)


def regex_flags_change_meaning(pattern: re.Pattern[Any]) -> bool:
    """Whether the flags on a compiled pattern make it match differently as ECMA.

    Such a pattern cannot be emitted as it is, because the document would accept
    a different set of strings than ``Match`` does.
    """
    return bool(pattern.flags & _MEANING_CHANGING_FLAGS)


# Regex syntax that Python's ``re`` accepts but ECMA-262, the dialect of a JSON
# Schema and OpenAPI ``pattern``, does not. A ``pattern`` using one of these would
# be rejected, or silently behave differently, in a consumer that is not Python.
# The detection is conservative: a false negative (a Python-only construct not
# listed) emits an invalid pattern, so err toward listing; a false positive only
# drops a valid pattern, the safe direction.
_PYTHON_ONLY_REGEX = re.compile(
    r"\(\?P[<=]"  # named group (?P<n>...) or backreference (?P=n)
    r"|\(\?\#"  # inline comment (?#...)
    r"|\(\?\("  # conditional (?(id)yes|no)
    r"|\(\?>"  # atomic group (?>...)
    rf"|{INLINE_REGEX_FLAGS}"  # inline flags (?i), scoped (?im:...) or (?-i:...)
    # possessive quantifier (*+ ++ ?+ }+): the quantifier after an even run of
    # backslashes, so ``\\*+`` (a literal backslash) counts and ``\*+`` does not
    r"|(?<!\\)(?:\\\\)*[*+?}]\+"
    r"|\\[AZ]"  # \A / \Z anchors, which ECMA-262 spells ^ / $
    # a class that opens with ``]``: a literal in Python, while ECMA-262 reads
    # ``[]`` as a class that matches nothing and ``[^]`` as one that matches all
    r"|(?<!\\)(?:\\\\)*\[\^?\]",
)


def ecma_pattern(pattern: re.Pattern[Any], *, anchor: bool) -> str | None:
    r"""Spell a compiled Python pattern as an ECMA-262 ``pattern``, None if it has none.

    A ``bytes`` pattern has no form (JSON strings are text), and neither has one
    that uses Python-only syntax or flags that change what it matches, nor one
    that ECMA would read wider anywhere (like ``\D``, see ``_ecma_drift``).

    One that ECMA only reads narrower, like ``\d`` (ASCII digits) or ``$`` (no
    final line break), goes as written: the document asks for the form senders
    use. That narrowing is counted with ``count_polarity_narrowing``, so a ``not``
    or an exactly-one ``oneOf`` around it, which would turn it into a widening,
    falls back. ``\s`` and ``\S`` read a whitespace set ECMA can list, so they go
    as that list (``[\t\n...]``), exactly.

    ``Match`` validates with ``re.match``, anchored at the start, where a
    ``pattern`` searches anywhere in the string. With ``anchor`` the source is
    wrapped as ``^(?:...)`` (grouped, so a top-level alternation stays under the
    anchor) unless it already starts with ``^``, so the document does not accept a
    value with a matching suffix that ``Match`` rejects.
    """
    source = pattern.pattern
    if (
        not isinstance(source, str)
        or _PYTHON_ONLY_REGEX.search(source)
        or regex_flags_change_meaning(pattern)
    ):
        return None

    ascii_only = bool(pattern.flags & re.ASCII)
    drift = _ecma_drift(source, ascii_only=ascii_only)
    if drift is _Drift.WIDER or _empty_string_reads_otherwise(pattern):
        return None

    if drift is _Drift.NARROWER:
        count_polarity_narrowing()

    # Python's whitespace is a set ECMA can list, so ``\s`` goes as that list.
    whitespace = _PYTHON_ASCII_WHITESPACE if ascii_only else _PYTHON_WHITESPACE
    source = _spell_whitespace(source, whitespace)

    # A leading ``^`` anchors only its own alternative: ``^a|b`` still finds the
    # ``b`` anywhere, so only a source without a top-level ``|`` can go as it is.
    if not anchor or (source.startswith("^") and not _alternates_at_top_level(source)):
        return source

    return f"^(?:{source})"


def _alternates_at_top_level(source: str) -> bool:
    """Whether a pattern has a ``|`` outside every group and character class.

    Reads classes the way Python does: a ``]`` right after the opening ``[`` or
    ``[^`` is a literal, not the end. Misreading one would hide a ``|`` and drop
    the wrapper the caller needs. ``Match`` only holds a pattern Python compiled,
    so the groups always balance.
    """
    depth = 0
    in_class = False
    index = 0
    while index < len(source):
        character = source[index]
        if character == "\\":
            index += 1
        elif in_class:
            in_class = character != "]"
        elif character == "[":
            in_class = True
            # A ``]`` first in the class, after an optional ``^``, is a literal.
            index += 1 if source[index + 1 : index + 2] == "^" else 0
            index += 1 if source[index + 1 : index + 2] == "]" else 0
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "|" and depth == 0:
            return True

        index += 1

    return False


@dataclass(frozen=True)
class _RegexToken:
    r"""One piece of a regex source, and where it stands.

    ``text`` is a single character, a backslash escape (``\d``), the opening of a
    class (``[`` or ``[^``), or the opening of a negative lookaround (``(?!`` or
    ``(?<!``). ``negated`` tells a class member whether its class is ``[^...]``
    (and a class opening whether it opens one). ``flipped`` is whether the token
    sits inside an odd number of negative lookarounds, which turn a match into a
    rejection and back.
    """

    text: str
    in_class: bool = False
    negated: bool = False
    flipped: bool = False


def _regex_tokens(source: str) -> Generator[_RegexToken]:
    """Split a regex source into tokens, reading classes the way Python does.

    A backslash and the character after it are one token, so an escape is only
    ever counted after an even run of backslashes. A ``]`` right after the
    opening ``[`` or ``[^`` is a literal, as in ``_alternates_at_top_level``.
    """
    in_class = negated = False
    class_body = 0
    lookarounds: list[bool] = []
    index = 0
    while index < len(source):
        flipped = sum(lookarounds) % 2 == 1
        character = source[index]

        if character == "\\":
            text = source[index : index + 2]
        elif in_class and character == "]" and index != class_body:
            in_class = negated = False
            text = character
        elif in_class:
            text = character
        elif character == "[":
            negated = source[index + 1 : index + 2] == "^"
            text = "[^" if negated else "["
            yield _RegexToken(text, negated=negated, flipped=flipped)
            in_class = True
            index += len(text)
            class_body = index
            continue
        elif character == "(":
            negative = source.startswith(("(?!", "(?<!"), index)
            text = source[index : source.index("!", index) + 1] if negative else "("
            lookarounds.append(negative)
        else:
            text = character
            if character == ")" and lookarounds:
                lookarounds.pop()

        yield _RegexToken(text, in_class=in_class, negated=negated, flipped=flipped)
        index += len(text)


class _Drift(Enum):
    """How the strings a pattern matches as ECMA-262 compare with Python's."""

    EXACT = "exact"
    NARROWER = "narrower"
    WIDER = "wider"


# How Python's ``re`` reads a construct of a ``str`` pattern compared with
# ECMA-262 without the ``u`` flag, the way JSON Schema validators commonly compile
# a ``pattern``. Measured, not reasoned: every code point, one character at a
# time, Python against node 22. "More" means Python matches more, so the document
# is narrower; "less" means the document is wider.
#
#   construct   no flag                                re.ASCII
#   \d  \w      more (any Unicode digit, letter)       the same
#   \D  \W      less                                   the same
#   \s          both: Python adds \x1c-\x1f and \x85,  less (six ASCII spaces)
#               ECMA adds \ufeff
#   \S          both                                   more
#   \b  \B      both (a boundary next to "٣")          the same (but see below)
#   .           more (ECMA also stops at \r, \u2028, \u2029)
#   $           more (Python also matches before a final \n)
#   [\b]        the same (a backspace in both)
#
# A ``[^...]`` class flips more and less for its members, and so does a negative
# lookaround. With the ``u`` flag ECMA reads the same sets. Without it ECMA
# counts an astral code point as two characters where Python counts one, which
# shifts any pattern that counts characters, not just these constructs; astral
# characters are read the ``u`` way here, as Python and ajv's default do.
#
# Before Python 3.14 a ``\B`` never matched the empty string, where ECMA's
# does: the one string an ASCII ``\B`` can read otherwise on (see
# ``_empty_string_reads_otherwise``). ``\s`` and ``\S`` never drift:
# the encoder spells them out as Python's whitespace (see ``_spell_whitespace``).
_PYTHON_READS_MORE = frozenset({r"\d", r"\w"})
_PYTHON_READS_LESS = frozenset({r"\D", r"\W"})
_PYTHON_READS_OTHERWISE = frozenset({r"\b", r"\B"})
_PYTHON_READS_MORE_OUTSIDE_A_CLASS = frozenset({".", "$"})
_ASCII_READS_THE_SAME = frozenset({r"\d", r"\w", r"\D", r"\W", r"\b", r"\B"})

# A numeric backreference, which repeats what a group took. Where a group's
# construct reads narrower as ECMA, the text it takes can differ, and a
# lookahead (which does not give back what it took) can turn that into a match
# Python never makes: ``^(?=(\w+))\1é$`` takes ``"aé"`` as ECMA only.
_BACKREFERENCE = re.compile(r"\\[1-9]")


def _empty_string_reads_otherwise(pattern: re.Pattern[str]) -> bool:
    r"""Whether an ASCII ``\B`` makes ECMA-262 take ``""`` where this Python does not.

    Before Python 3.14 a ``\B`` never matched the empty string, ECMA's always
    does. That is the only string they disagree on, so trying ``""`` against
    the ECMA reading, the empty string allowed, settles it: ``^a\B`` agrees,
    ``\B`` alone does not. From 3.14 on the two always agree.
    """
    if not pattern.flags & re.ASCII or r"\B" not in pattern.pattern:
        return False

    ecma_reading = _spell_whitespace(
        pattern.pattern, _PYTHON_ASCII_WHITESPACE, {r"\B": r"(?:\B|\A\Z)"}
    )
    takes_empty = re.compile(ecma_reading, pattern.flags).match("") is not None
    return takes_empty != (pattern.match("") is not None)


def _ecma_drift(source: str, *, ascii_only: bool) -> _Drift:
    r"""How a Python pattern's matches change when ECMA-262 reads its source.

    Wider as soon as one construct makes ECMA match a string Python rejects;
    narrower when ECMA only ever rejects strings Python matches. Under
    ``re.ASCII`` the word and digit escapes read exactly as ECMA reads them.
    """
    narrower = False
    for token in _drifting_tokens(source):
        text = token.text
        if ascii_only and text in _ASCII_READS_THE_SAME:
            continue

        if text in _PYTHON_READS_OTHERWISE:
            return _Drift.WIDER

        if text in _PYTHON_READS_MORE:
            reads_more = True
        elif text in _PYTHON_READS_LESS:
            reads_more = False
        elif text in _PYTHON_READS_MORE_OUTSIDE_A_CLASS and not token.in_class:
            reads_more = True
        else:
            continue

        # A ``[^...]`` class or a negative lookaround rejects what the construct
        # matches, so it turns Python's extra matches into extra rejections.
        if not reads_more ^ token.negated ^ token.flipped:
            return _Drift.WIDER

        narrower = True

    if narrower and any(
        _BACKREFERENCE.fullmatch(token.text) for token in _regex_tokens(source)
    ):
        return _Drift.WIDER

    return _Drift.NARROWER if narrower else _Drift.EXACT


# An escape beside its complement in one class makes the class match every
# character (or none, negated), in both dialects: ``[\s\S]`` is the usual way
# to write "anything, line breaks too".
_COMPLEMENTS = ({r"\d", r"\D"}, {r"\w", r"\W"}, {r"\s", r"\S"})


def _drifting_tokens(source: str) -> Generator[_RegexToken]:
    r"""Yield the tokens of a pattern that can read differently as ECMA-262.

    Leaves out the members of a class an escape and its complement fill, and a
    ``\b`` inside a class, which is a backspace in both dialects.
    """
    members: list[_RegexToken] | None = None
    for token in _regex_tokens(source):
        if token.in_class:
            if members is not None and token.text != r"\b":
                members.append(token)
        elif members is not None:
            # The token after the members is the ``]`` that closes the class.
            escapes = {member.text for member in members}
            if not any(pair <= escapes for pair in _COMPLEMENTS):
                yield from members
            members = None
        elif token.text in {"[", "[^"}:
            members = []
        else:
            yield token


# The whitespace each dialect's ``\s`` matches, as class members both dialects
# read alike (measured, see the table above). Python's adds ``\x1c``-``\x1f`` and
# ``\x85`` and lacks ECMA's ``\ufeff``; under ``re.ASCII`` it is the first six.
_PYTHON_WHITESPACE = (
    r"\t\n\x0b\x0c\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
)
_PYTHON_ASCII_WHITESPACE = r"\t\n\x0b\x0c\r "
_ECMA_WHITESPACE = (
    r"\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)

# ECMA spellings outside a class that Python reads otherwise, and the Python
# that reads them the ECMA way: a ``.`` that stops at every line terminator, not
# at ``\n`` alone, and a ``$`` that is the very end (``\Z``), where Python's also
# matches before a final line break. A ``\B`` takes the empty string too, which
# Python's only does from 3.14 on.
_ECMA_OUTSIDE_A_CLASS = {
    ".": r"[^\n\r\u2028\u2029]",
    "$": r"\Z",
    r"\B": r"(?:\B|\A\Z)",
}


_ASCII_DIGITS = frozenset("0123456789")


def _spell_whitespace(
    source: str, whitespace: str, outside_a_class: dict[str, str] | None = None
) -> str:
    r"""Rewrite a pattern's ``\s`` and ``\S`` as an explicit ``whitespace`` class.

    The result reads the same in Python and ECMA-262, whichever dialect's
    whitespace ``whitespace`` lists. ``outside_a_class`` respells more tokens
    outside a class. ``\S`` has no form inside a class of members, so a class
    holding one is split: ``[a\S]`` is ``a`` or anything but whitespace, and
    ``[^a\S]`` is whitespace that is not ``a``.

    The source has to compile in Python already: a class that never closes, or
    a range ending on ``\s``, would come out with a different meaning.
    """
    outside = {r"\s": f"[{whitespace}]", r"\S": f"[^{whitespace}]"}
    outside |= outside_a_class or {}
    parts: list[str] = []
    members: list[str] = []
    in_class = negated = excludes_whitespace = after_a_drop = False
    for token in _regex_tokens(source):
        text = token.text
        if token.in_class:
            # An ASCII digit right after a dropped ``\S`` would join the escape
            # before it (``[\0\S11]`` would read ``\011``, a tab), so it goes as
            # hex. Only ASCII: ``"٣"`` is a digit to ``isdigit`` but no escape's.
            if after_a_drop and text in _ASCII_DIGITS:
                text = f"\\x{ord(text):02x}"
            after_a_drop = text == r"\S"

            if text == r"\s":
                members.append(whitespace)
            elif text == r"\S":
                excludes_whitespace = True
            else:
                members.append(text)
        elif in_class:
            # The token after the members is the ``]`` that closes the class.
            body = "".join(members)
            parts.append(
                _class_with_whitespace(
                    body, whitespace, negated=negated, excludes=excludes_whitespace
                )
            )
            in_class = False
        elif text in {"[", "[^"}:
            members, in_class, excludes_whitespace = [], True, False
            negated = token.negated
        else:
            parts.append(outside.get(text, text))

    return "".join(parts)


def _class_with_whitespace(
    body: str, whitespace: str, *, negated: bool, excludes: bool
) -> str:
    r"""Spell a class whose members are ``body``, and ``\S`` when it ``excludes``."""
    # The members of ``[^^a]`` start with a literal ``^``, which would negate a
    # class of their own if it stood first there unescaped.
    if body.startswith("^"):
        body = "\\" + body

    if not excludes:
        return f"[{'^' if negated else ''}{body}]"

    if negated:
        return f"(?:(?![{body}])[{whitespace}])" if body else f"[{whitespace}]"

    # The second branch takes only the whitespace among the members. A plain
    # ``[body]`` there would overlap the first branch on every other member, and
    # under a quantifier (``[a\S]+``) two branches taking the same character
    # backtrack exponentially, in the decoder and in every consumer alike.
    if not body:
        return f"[^{whitespace}]"

    return f"(?:[^{whitespace}]|(?=[{body}])[{whitespace}])"


def _opens_a_class_on_a_bracket(source: str) -> bool:
    """Whether a class opens on ``]``, which Python reads as its first member.

    Read by tokens, not text: in ``[[]]`` the ``[]`` is a member ``[`` and the
    ``]`` that closes the class, the same in both dialects.
    """
    previous = None
    for token in _regex_tokens(source):
        if previous in {"[", "[^"} and token.in_class and token.text == "]":
            return True

        previous = token.text

    return False


def compile_ecma_pattern(source: str) -> re.Pattern[str]:
    r"""Compile an ECMA-262 ``pattern`` into a Python pattern that matches the same.

    Raises ``re.error`` for a source Python cannot compile. ``re.ASCII`` reads
    ``\d``, ``\w`` and ``\b`` (and their complements) the way ECMA does, without
    the ``u`` flag or with it. The rest is spelled out: ``\s`` and ``\S`` as
    ECMA's whitespace, ``.`` as ECMA's line terminators and ``$`` as the very end.
    Without that a decoded ``\d`` would take ``"٣"``, which every JSON Schema
    validator turns away: a decoded schema wider than its document.
    """
    # Python's own parser first: it refuses a range with a class escape at one
    # end (``[\x00-\s]``), which ECMA reads as a literal ``-``, and the list
    # spelled in for ``\s`` would otherwise turn into a range there. A ``-``
    # after a finished range (``[a-z-\s]``) is a literal to both, and passes.
    re.compile(source, re.ASCII)

    # ECMA reads a class that opens on ``]`` as empty (``[]`` matches nothing,
    # ``[^]`` anything), Python as a literal ``]`` member: ``[]a]`` would take
    # ``"a"``, which ECMA never matches. Refused rather than guessed.
    if _opens_a_class_on_a_bracket(source):
        message = "a class that opens on ']' reads otherwise in ECMA-262"
        raise re.error(message, source)

    python = _spell_whitespace(source, _ECMA_WHITESPACE, _ECMA_OUTSIDE_A_CLASS)
    return re.compile(python, re.ASCII)


def ordered_values(values: Any) -> list[Any]:
    """List a container's values, sorting a set so the emitted schema is stable.

    A list or tuple keeps the author's order. A set or frozenset has none, so its
    values are sorted by ``repr`` to keep codec output deterministic across runs
    (stable snapshots, no spurious schema diffs, no cache misses).
    """
    if isinstance(values, set | frozenset):
        return sorted(values, key=repr)
    return list(values)


# What ``single_item_type`` returns for a tuple of mixed types. Not ``None``:
# ``list[None]`` declares ``None`` as its item type.
MIXED_ITEMS = object()


def single_item_type(args: tuple[Any, ...]) -> Any:
    """Return the one item type a ``list``/``set``/``tuple`` alias declares.

    ``tuple[int, ...]`` and ``tuple[int, int]`` declare ``int``; ``tuple[int,
    str]`` declares no single item type, and neither does ``list[...]``, which
    names no type at all: both give ``MIXED_ITEMS``. Asked without ``==``, which a
    class with its own metaclass could answer with code of its own (see
    ``same_declared``).
    """
    items = [arg for arg in args if arg is not Ellipsis]
    if not items:
        return MIXED_ITEMS

    first = items[0]
    return first if all(same_declared(item, first) for item in items) else MIXED_ITEMS


def same_declared(left: Any, right: Any) -> bool:
    """Whether two type arguments name the same type, without running ``__eq__``.

    Identity settles a plain class. Two parameterized types (``list[int]``, a
    ``|`` union) are new objects each time they are written, so they match when
    their origins are the same object and their arguments match the same way.
    """
    if left is right:
        return True

    origin = get_origin(left)
    if origin is None or origin is not get_origin(right):
        return False

    left_args, right_args = get_args(left), get_args(right)
    return len(left_args) == len(right_args) and all(
        same_declared(left_arg, right_arg)
        for left_arg, right_arg in zip(left_args, right_args, strict=True)
    )


type _Bound = int | float | None


def numeric_bounds(low: Any, high: Any) -> tuple[_Bound, _Bound, bool]:
    """Return a range's bounds as JSON numbers, and whether one was lost.

    ``minimum`` and ``maximum`` take a finite number. A ``bool`` is a number in
    Python, where ``True`` compares as ``1``, but not in JSON, so it becomes the
    number it compares as. An infinite bound on its own side (``-inf`` low,
    ``inf`` high) bounds nothing, so leaving it out is exact. Any other bound has
    no JSON form (a ``datetime``, the other infinity, ``nan``): it is left out
    too, and the third value says so, because the document is then wider.
    """
    minimum, low_lost = _numeric_bound(low, open_end=-math.inf)
    maximum, high_lost = _numeric_bound(high, open_end=math.inf)
    return minimum, maximum, low_lost or high_lost


def _numeric_bound(value: Any, *, open_end: float) -> tuple[_Bound, bool]:
    """Return one bound as a JSON number (or None), and whether it was lost."""
    if value is None:
        return None, False

    # ``json_safe`` already turned a non-finite float into ``UNREPRESENTABLE``, so
    # a number here is finite. A ``bool`` becomes the number it compares as.
    safe = json_safe(value)
    if isinstance(safe, int | float):
        return (int(safe) if isinstance(safe, bool) else safe), False

    # Only a bound that is the open-ended infinity bounds nothing. A finite
    # ``Decimal`` too large for a float turns into one on the way, and it still
    # bounds. Asked of the exact types only, so no subclass comparison runs, and
    # without ``==``: a signalling NaN ``Decimal`` raises on any comparison.
    if type(value) is float and math.isinf(value):
        reaches_down = value < 0
    elif type(value) is Decimal and value.is_infinite():
        reaches_down = value.is_signed()
    else:
        return None, True
    return None, reaches_down is not (open_end < 0)


def json_safe(value: Any) -> Any:  # noqa: PLR0911
    """Convert a value to a JSON-representable form, or ``UNREPRESENTABLE``.

    Both codecs must emit a document ``json.dumps`` accepts (an emitted ``const``,
    ``enum``, ``default``, or numeric bound holding a raw ``datetime``, ``Decimal``,
    ``Enum`` member, or ``bytes`` would otherwise crash the caller). Datetimes
    render ISO, a ``Decimal`` renders a float, an ``Enum`` member renders its
    value, and a tuple or set renders a list (JSON has no tuple, and a value on
    the wire arrives as a list anyway). Anything with no clean JSON form is
    reported unrepresentable so the caller can omit it. That includes an infinity
    or a NaN: JSON has no such number, and ``json.dumps`` writes one only as the
    non-standard ``Infinity`` or ``NaN``.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else UNREPRESENTABLE
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, Enum):
        return json_safe(value.value)
    if isinstance(value, Decimal):
        # A signalling NaN raises on conversion, and a finite Decimal beyond a
        # float's range converts to an infinity; neither is a JSON number. Nor is
        # one the float only rounds to (``Decimal("0.1")``, a 17-digit integer):
        # rendered, it would match a number the ``Decimal`` does not. The builtin
        # conversion is used, so a subclass's own ``__float__`` cannot say
        # otherwise than what the check saw.
        if not Decimal.is_finite(value):
            return UNREPRESENTABLE
        as_float = Decimal.__float__(value)
        if not math.isfinite(as_float) or not Decimal.__eq__(value, as_float):
            return UNREPRESENTABLE
        return as_float
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, list | tuple | set | frozenset):
        converted = [json_safe(item) for item in ordered_values(value)]
        return UNREPRESENTABLE if UNREPRESENTABLE in converted else converted
    if isinstance(value, dict):
        items = {key: json_safe(item) for key, item in value.items()}
        if any(not isinstance(key, str) for key in items) or (
            UNREPRESENTABLE in items.values()
        ):
            return UNREPRESENTABLE
        return items
    return UNREPRESENTABLE


# How a network/identifier validator renders as a string, shared by the JSON
# Schema and OpenAPI codecs so the two cannot drift. ``FORMAT_BY_TYPE`` carries a
# standard ``format`` keyword; ``STRING_TYPES`` has no standard format, so it
# renders as a plain string.
FORMAT_BY_TYPE: dict[type, str] = {
    IPv4Address: "ipv4",
    IPv6Address: "ipv6",
    UUID: "uuid",
    Hostname: "hostname",
    Fqdn: "hostname",
}
STRING_TYPES = (
    IPAddress,
    IPNetwork,
    MacAddress,
    NormalizeMacAddress,
    TimeZone,
    TimeZoneInfo,
    AsTimezone,
    Slug,
    Alpha,
    Alphanumeric,
    ASCII,
    PrintableASCII,
    NoWhitespace,
    StartsWith,
    EndsWith,
    ByteLength,
    HexColor,
    IsRegex,
    Hex,
    ULID,
    CreditCard,
    IBAN,
    DataURI,
    E164,
)


def string_format(json_format: str) -> dict[str, Any]:
    """Render a string with a ``format``, and record it as a widening.

    A ``format`` is an annotation unless the consumer asserts formats, and even
    asserted, its reading and the validator's part ways at the edges. So the
    rendering accepts more than its validator. On its own that is the allowed
    direction, but an exactly-one ``oneOf`` around it has to know (see
    ``note_widening``): ``SomeOf([Email(), str], 1, 1)`` takes ``"abc"``, which
    both branches of a ``oneOf`` match when nobody asserts ``email``.
    """
    note_widening()
    return {"type": "string", "format": json_format}


def base64_string() -> dict[str, Any]:
    """Render a ``Base64`` string, and record it as a widening.

    ``contentEncoding`` is an annotation too, never asserted, so it widens the
    way a ``format`` does (see ``string_format``).
    """
    note_widening()
    return {"type": "string", "contentEncoding": "base64"}


# The fixed ranges of ``Port`` and ``Percentage``, as ``render_typed`` writes them.
_PORT_MIN = 1
_PORT_MAX = 65535
_PERCENT_MIN = 0
_PERCENT_MAX = 100


def render_typed(node: Any) -> dict[str, Any] | None:
    """Render the network, identifier, and numeric-bound validators, or None.

    Both encoders render these the same way, so they share this one.
    """
    for validator_type, json_format in FORMAT_BY_TYPE.items():
        if isinstance(node, validator_type):
            return string_format(json_format)

    if isinstance(node, STRING_TYPES):
        return {"type": "string"}

    if isinstance(node, Port):
        return {"type": "integer", "minimum": _PORT_MIN, "maximum": _PORT_MAX}

    if isinstance(node, Percentage | FromPercentage):
        return {"type": "number", "minimum": _PERCENT_MIN, "maximum": _PERCENT_MAX}

    if isinstance(node, Base64):
        return base64_string()

    return None


def tagged_format(node: Any) -> dict[str, Any] | None:
    """Render a validator that names its string ``format``, or None if it names none.

    ``Email()``, ``Url()`` and ``FqdnUrl()`` build a new closure on every call, so
    no identity check finds them. Each tags its closure with
    ``__probatio_json_format__`` instead, and a validator of the caller's own may
    do the same. The bare factories carry no tag, and each encoder keeps its own
    rendering for those.
    """
    json_format = getattr(node, "__probatio_json_format__", None)
    if json_format is None:
        return None

    return string_format(json_format)


# The date and time validators, string and ``As*`` parser alike, with the
# ``format`` each is in ISO form. Date and Time subclass Datetime, so they come
# first. The ``As*`` parsers are no subclasses, but read the same string.
_TEMPORAL_FORMATS: tuple[tuple[Any, str], ...] = (
    (Date | AsDate, "date"),
    (Time | AsTime, "time"),
    (Datetime | AsDatetime, "date-time"),
)


def temporal_format(node: Any) -> dict[str, Any] | None:
    """Render a date or time validator as a string, or None if not one.

    The ``format`` only goes on for the ISO form. A custom ``strptime`` pattern
    (``Datetime("%Y")``) reads strings the format rejects, like ``"2024"``, so
    a consumer that asserts the format would turn away what the schema takes.
    The string validators mark ISO with their ``DEFAULT_FORMAT``; the ``As*``
    parsers use ``format=None``, so comparing against ``DEFAULT_FORMAT`` (absent,
    so ``None``) covers both.
    """
    for validator_types, json_format in _TEMPORAL_FORMATS:
        if not isinstance(node, validator_types):
            continue

        if node.format != getattr(node, "DEFAULT_FORMAT", None):
            # Any string passes the document, where the validator reads only
            # the strings its pattern parses: a widening an exactly-one
            # ``oneOf`` around it has to hear.
            note_widening()
            return {"type": "string"}

        return string_format(json_format)

    return None


def default_to_schema(node: Any) -> dict[str, Any] | None:
    """Render a ``DefaultTo``, or None if not one.

    ``DefaultTo`` accepts any value and substitutes its default for a missing
    one, so the only keyword it carries is the ``default`` annotation, and none
    when the default has no JSON form. A callable default is called, as the
    validator does. On its own it sits beside no ``type``, which keeps it valid
    OpenAPI 3.0 too, where a ``default`` has to satisfy the schema it sits in.
    """
    if not isinstance(node, DefaultTo):
        return None

    default = json_safe(node.default())
    return {} if default is UNREPRESENTABLE else {"default": default}


def drop_unfit_default(schema: dict[str, Any]) -> dict[str, Any]:
    """Drop a merged ``default`` the ``type`` beside it turns away.

    ``All(str, DefaultTo(5))`` merges to ``{"type": "string", "default": 5}``.
    OpenAPI 3.0 requires a ``default`` to satisfy the schema it sits in, and the
    default can never apply anyway: ``str`` turns ``None`` away before
    ``DefaultTo`` would replace it. Only the JSON type is compared, with an
    OpenAPI 3.0 ``nullable`` admitting null, and dropping an annotation never
    changes what the document accepts.
    """
    declared = schema.get("type")
    if "default" not in schema or not isinstance(declared, str):
        return schema

    allowed = {declared, "null"} if schema.get("nullable") is True else {declared}
    if allowed & _json_types(schema["default"]):
        return schema

    return {key: value for key, value in schema.items() if key != "default"}


# The JSON type of each JSON-safe Python type but the numbers, which
# ``_json_types`` reads on their own.
_JSON_TYPE_BY_PYTHON_TYPE: tuple[tuple[type, str], ...] = (
    (type(None), "null"),
    (bool, "boolean"),
    (float, "number"),
    (str, "string"),
    (list, "array"),
    (dict, "object"),
)


def _json_types(value: Any) -> set[str]:
    """Return the JSON types a JSON-safe value has.

    An ``int`` is an ``integer`` and a ``number`` both, and a ``bool`` is a
    ``boolean`` only, however Python compares it. A ``float`` is a ``number``
    only, even ``5.0``: JSON Schema 2020-12 calls it an integer, but OpenAPI
    3.0 does not, and dropping the annotation is harmless where it would fit.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return {"integer", "number"}

    return {
        json_type
        for python_type, json_type in _JSON_TYPE_BY_PYTHON_TYPE
        if isinstance(value, python_type)
    }
