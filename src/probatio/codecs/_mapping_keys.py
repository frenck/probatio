"""One reading of a mapping schema's keys, shared by both encoders.

Each key is classified once: its marker chain resolved, what kind of key it is,
which names it spells, and whether the mapping demands it. The facts that depend
on every key together (the names two keys can match, the names an ``Any`` key may
lose to a key tried first, the groups that cannot be rendered) come out of the
same pass. ``to_json_schema`` and ``to_openapi`` both walk the result rather than
the raw mapping, so they cannot disagree about what a key is.

The validation engine does not use it. ``_compile.py`` shares the primitives
underneath (``resolve_key`` and ``matching_rank``), but it builds every schema,
skips the chain resolver for the common ``Required`` and ``Optional`` keys, and
has no use for the names and precedence a document needs.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import Any

from probatio._compile import matching_rank
from probatio.codecs._describe import describing_all, description_of, encoded_as
from probatio.error import SchemaError
from probatio.markers import (
    Alias,
    Extra,
    Forbidden,
    Marker,
    Optional,
    Remove,
    Required,
    Secret,
    Undefined,
    _KeyFacets,
    resolve_key,
)
from probatio.validators import Any as AnyValidator


class KeyKind(Enum):
    """What a mapping key matches, read as a JSON object's property names."""

    NAME = "name"
    """A string literal: one property, found by lookup."""

    NAMES = "names"
    """An ``Any`` over string literals: a fixed set of properties."""

    SHAPE = "shape"
    """A type, a callable, or a literal that may equal a name: no property of its own."""

    NAMELESS = "nameless"
    """A literal that never equals a property name (``1``, ``None``)."""


@dataclass(frozen=True, slots=True)
class MappingKey:
    """One key of a mapping schema, with everything an encoder reads off it."""

    key: Any
    """The key as written in the schema, markers and all."""

    value: Any
    """The value schema the key maps to."""

    marker: Marker | None
    """The presence or removal marker governing the key, or None for a bare key."""

    name: Any
    """The bare key underneath every marker, read as what it is described as."""

    in_place: Any
    """The key as the engine would see it with its description written in place.

    The outermost layer only, which is what decides where the engine tries it.
    """

    followed: tuple[Any, ...]
    """The nodes whose description was followed to reach ``name``.

    A key schema is rendered with these marked as being described, the way a
    value's description is, so a description holding its own node renders that
    node opaque instead of reading it once more.
    """

    secret: bool
    """Whether any layer of the chain marks the key ``Secret``."""

    description: Any
    """The first description found walking the chain, or None."""

    kind: KeyKind
    """What the bare key matches; see ``KeyKind``."""

    names: list[str]
    """The names the key spells: its own for ``NAME``, the listed ones for ``NAMES``.

    Empty for the other kinds, which spell no name.
    """

    demands: bool
    """Whether the mapping demands the key be present; see ``_demands_presence``."""

    claimed: str | None
    """The canonical name an ``Alias`` claims without accepting, or None."""


@dataclass(frozen=True, slots=True)
class MappingKeys:
    """A mapping schema's keys, classified once, and what follows from all of them."""

    entries: tuple[MappingKey, ...]
    """Every key, in declaration order."""

    tried: tuple[MappingKey, ...]
    """The keys the engine tries rather than looks up, in the order it tries them."""

    takers: tuple[MappingKey, ...]
    """The keys that may take a name the object does not declare, in that order.

    The ``tried`` keys, behind the literal keys of unknown equality (see
    ``unknown_literal``). Those are looked up, so they get their name before
    anything is tried, and which name that is only their own ``__eq__`` knows.
    """

    contested: frozenset[str]
    """Names more than one key can match; see ``_contested``."""

    handed_elsewhere: frozenset[str]
    """Names an ``Any`` key lists that another key may take first."""

    claimed_names: frozenset[str]
    """Canonical names an ``Alias`` claims without accepting, wherever declared."""

    literal_names: frozenset[str]
    """Names a literal key owns, whatever its marker.

    The engine finds a literal key by lookup before it tries any other key, so the
    name is that key's: ``Optional("a")``, ``Required("a")``, ``Remove("a")`` and
    ``Forbidden("a")`` alike.
    """

    abandoned_groups: frozenset[str]
    """Group names holding a member whose presence cannot be written down."""


def resolve_described_key(key: Any) -> tuple[_KeyFacets, Any, tuple[Any, ...]]:
    """Resolve a key's marker chain the way an encoder reads it.

    Like ``resolve_key``, but each layer is first read as what it is described
    as, so a key described as ``Required("port")`` resolves as that key written
    in place: its marker, its default, its name. Validation never reads a
    description, so this lives here, and the engine's own resolver is untouched.

    Returns the facets, the key's outermost layer as written in place (what
    ``matching_rank`` reads), and the nodes whose description was followed. A
    node met again on the way is not followed twice: it is the opaque key it is.
    """
    followed: list[Any] = []
    secret = False
    presence: Marker | None = None
    msg: str | None = None
    description: Any = None

    # Most keys have no description, so that is asked before the walk is set up.
    node = in_place = key if description_of(key) is None else _follow(key, followed)
    while isinstance(node, Marker):
        if msg is None and node.msg is not None:
            msg = node.msg
        if description is None and node.description is not None:
            description = node.description
        if isinstance(node, Secret):
            secret = True
        elif presence is None:
            presence = node
        else:
            message = (
                "a mapping key carries two presence markers: "
                f"{type(presence).__name__} and {type(node).__name__}"
            )
            raise SchemaError(message)
        node = node.schema
        if type(node) is not str:
            # A plain name, the usual key under a marker, has no description.
            node = _follow(node, followed)

    if secret and (isinstance(node, type) or callable(node)):
        message = "Secret must wrap a concrete key, not a type or callable"
        raise SchemaError(message)

    facets = _KeyFacets(node, presence, secret, msg, description)
    return facets, in_place, tuple(followed)


def _follow(node: Any, followed: list[Any]) -> Any:
    """Follow ``node``'s descriptions, adding each node followed to ``followed``."""
    while not (followed and any(seen is node for seen in followed)):
        description = description_of(node)
        if description is None:
            break

        followed.append(node)
        node = description

    return node


def classify_mapping(node: dict[Any, Any], *, required_default: bool) -> MappingKeys:
    """Classify every key of a mapping schema, and the mapping as a whole.

    ``required_default`` is the schema-wide required policy in force, which decides
    whether a bare key is demanded.

    A chain the engine refuses (two presence markers, a ``Secret`` around a type)
    raises ``SchemaError`` here, before the encoder renders anything.
    """
    entries = tuple(
        _classify_key(key, value, required_default=required_default)
        for key, value in node.items()
    )
    # A literal key is found by lookup. Every other key is tried in the order the
    # engine ranks them, and keys of one rank in the order they were written,
    # which a stable sort over the declaration order keeps.
    tried = tuple(
        sorted(
            (entry for entry in entries if _is_tried(entry.name)),
            key=lambda entry: matching_rank(
                entry.in_place, catches_all=entry.name is Extra
            ),
        )
    )
    # A literal whose name is unknown comes first: the lookup that finds it runs
    # before any key is tried.
    takers = (*(entry for entry in entries if unknown_literal(entry.name)), *tried)
    contested = _contested(entries)

    return MappingKeys(
        entries=entries,
        tried=tried,
        takers=takers,
        contested=contested,
        handed_elsewhere=_handed_elsewhere(takers),
        claimed_names=frozenset(
            entry.claimed for entry in entries if entry.claimed is not None
        ),
        literal_names=frozenset(
            entry.name for entry in entries if entry.kind is KeyKind.NAME
        ),
        abandoned_groups=_abandoned_groups(entries, contested),
    )


def _classify_key(key: Any, value: Any, *, required_default: bool) -> MappingKey:
    """Read one key: resolve its marker chain, then sort it into a ``KeyKind``."""
    facets, in_place, followed = resolve_described_key(key)
    marker = facets.marker
    name = facets.key

    if isinstance(name, str):
        # The usual key, a plain name, sorted without the walk below.
        kind, names = KeyKind.NAME, [name]
    elif followed:
        # Read with the key's descriptions in force, as a value's are rendered.
        with describing_all(followed):
            kind, names = _kind_of(name)
    else:
        kind, names = _kind_of(name)

    return MappingKey(
        key=key,
        value=value,
        marker=marker,
        name=name,
        in_place=in_place,
        followed=followed,
        secret=facets.secret,
        description=facets.description,
        kind=kind,
        names=names,
        # A raw ``Extra`` key is the catch-all for names nothing else matched; the
        # compiler special-cases exactly that spelling as optional, whatever the
        # schema-wide policy says. A *wrapped* one (``Required(Extra)``) resolves to
        # the same key but follows ordinary marker rules, so the test is on the raw
        # mapping key, not on what it resolves to.
        demands=in_place is not Extra
        and _demands_presence(marker, required_default=required_default),
        claimed=(
            _claimed_canonical_name(marker, name) if isinstance(marker, Alias) else None
        ),
    )


def _kind_of(name: Any) -> tuple[KeyKind, list[str]]:
    """Sort a bare key other than a ``str`` into a ``KeyKind``, with its names."""
    listed = literal_any_names(name)
    if listed is not None:
        return KeyKind.NAMES, listed

    if _is_shape_key(name):
        return KeyKind.SHAPE, []

    return KeyKind.NAMELESS, []


def _is_tried(name: Any) -> bool:
    """Whether the engine tries a key against each name rather than looking it up.

    This is the engine's own test, and deliberately not ``KeyKind.SHAPE``: a
    literal of unknown equality is looked up, not tried (see ``unknown_literal``).
    """
    return isinstance(name, type) or callable(name)


def unknown_literal(name: Any) -> bool:
    """Whether a key is a literal that may equal a name nobody can read off it.

    ``UserString("a")`` hashes and compares like ``"a"``, so the engine's lookup
    finds it under that name, ahead of every key it tries. Which name that is,
    only the key's own ``__eq__`` can say, and the encoders run no user code, so
    such a key may take any name the object does not declare. A ``str``, even a
    subclass, spells its own name and is a ``KeyKind.NAME`` instead.
    """
    return (
        not isinstance(name, str)
        and not _is_tried(name)
        and type(name).__eq__ not in _NAMELESS_EQUALITY
    )


def _contested(entries: tuple[MappingKey, ...]) -> frozenset[str]:
    """Names an ``Any`` key of a mapping cannot be assumed to receive.

    A presence rule is only honest when the key it is written for is the one the
    engine actually hands the name to, and several things can take it first: a
    literal key (which wins whatever the declaration order), an ``Alias`` under any
    of its accepted names, another ``Any`` listing the same name, and a variable
    key (``{str: ...}``), which matches anything and wins when the engine tries it
    first. Which key that is depends on the kinds of both keys and on where they
    are declared, so rather than model the engine's precedence this reports every
    name it cannot prove is safely owned; the codecs then leave the rule out.
    ``Extra`` is excluded: it is the catch-all for names nothing else matched, so
    it never takes one first. A ``Remove(Extra)`` does count, because a ``Remove``
    is tried before the rest.

    The properties are unaffected and always emitted. Only the object-level rule,
    which would otherwise contradict validation in either direction, is dropped.
    """
    counts: Counter[str] = Counter()
    listed_by_any: list[str] = []
    variable_key = False
    for entry in entries:
        name = entry.name
        if isinstance(entry.marker, Alias):
            # The canonical name is claimed even when it is not accepted: the key
            # takes the value under it and then rejects it, so nothing else sees it.
            counts.update(
                {
                    claimed
                    for claimed in (*entry.marker.input_names, name)
                    if isinstance(claimed, str)
                }
            )
            continue
        if entry.kind is KeyKind.NAME:
            counts[name] += 1
            continue
        if entry.kind is KeyKind.NAMES:
            counts.update(entry.names)
            listed_by_any.extend(entry.names)
            continue
        if name is Extra:
            # The catch-all is tried last, so it takes no name from another key.
            # Unless it is a ``Remove``, which is tried first like any ``Remove``.
            variable_key = variable_key or isinstance(entry.marker, Remove)
            continue
        if _is_tried(name) or unknown_literal(name):
            # Only a key matching by shape, or a literal of unknown equality, can
            # take a name it does not spell. A non-string literal (``{1: ...}``)
            # matches no JSON property name.
            variable_key = True

    contested = {name for name, count in counts.items() if count > 1}
    if variable_key:
        contested.update(listed_by_any)
    return frozenset(contested)


def _handed_elsewhere(takers: tuple[MappingKey, ...]) -> frozenset[str]:
    """Names an ``Any`` key lists that the engine may hand to another key first.

    A key that matches by shape is tried in the order the engine ranks them, and
    the first one that takes a name decides what its value has to be. So the value
    schema of ``Any("a", "b")`` only describes ``a`` when nothing is tried before
    that key: with ``{Optional(Any("a", "b")): int, Remove(str): str}`` the
    ``Remove`` goes first and a string under ``a`` is valid.

    Whether an earlier key really matches a name is a question for the key, which
    may be any callable, so it is not asked: every key tried earlier counts,
    except another ``Any`` of names, which takes exactly the names it lists.
    Literal keys are found by lookup, and the codecs already let a literal key
    keep its own property. One of unknown equality is in this order, at its
    head: it may be found under any name, before anything is tried.
    """
    handed_elsewhere: set[str] = set()
    names_seen: set[str] = set()
    shape_key_seen = False
    for entry in takers:
        if entry.kind is not KeyKind.NAMES:
            shape_key_seen = True
            continue

        listed = entry.names
        handed_elsewhere.update(listed if shape_key_seen else names_seen & set(listed))
        names_seen.update(listed)

    return frozenset(handed_elsewhere)


def _abandoned_groups(
    entries: tuple[MappingKey, ...], contested: frozenset[str]
) -> frozenset[str]:
    """Group names holding a member whose presence cannot be written down.

    A group means all of its members or none of them, so rendering the rest
    without one says something different: an ``Inclusive`` group would tie
    together fewer keys than it governs, and a required ``Exclusive`` group would
    demand one of the members that remain, rejecting input the mapping accepts.
    One unrenderable member therefore abandons the whole group.

    A member is unrenderable when it matches by shape rather than by name, or when
    a name it lists is contested (see ``_contested``). Inclusive and exclusive
    group names share one namespace here; using one string for both kinds would
    abandon both, which drops a rule rather than emitting a wrong one.
    """
    abandoned: set[str] = set()
    for entry in entries:
        # Read the attribute rather than test its value: "" is a legal group name
        # and a falsy one would otherwise fall through as no group at all.
        for attribute in ("group_of_inclusion", "group_of_exclusion"):
            if hasattr(entry.marker, attribute):
                group = getattr(entry.marker, attribute)
                break
        else:
            continue
        if not entry.names or not contested.isdisjoint(entry.names):
            abandoned.add(group)
    return frozenset(abandoned)


def literal_any_names(key: Any) -> list[str] | None:
    """Return the names an ``Any`` key lists, or None when it is not such a key.

    Only an ``Any`` made entirely of string literals names a fixed set of
    properties. One holding a type or validator (``Any(str, int)``) is a variable
    key like any other callable, and a non-string literal never matches a JSON
    key. Shared so both codecs agree on which keys expand; stringifying the
    members without this check emits a property literally named
    ``"<class 'str'>"``.
    """
    if not isinstance(key, AnyValidator) or not key.validators:
        return None
    # A subclass with its own ``__call__`` matches whatever that says, which may
    # be names it does not list, so it is a key that matches by shape.
    if type(key).__call__ is not AnyValidator.__call__:
        return None
    # A described branch is read as what it is described as.
    branches = [encoded_as(branch) for branch in key.validators]
    if not all(isinstance(branch, str) for branch in branches):
        return None
    # ``Any("a", "a")`` names one property, so dedupe rather than emit the same
    # property and the same ``required`` branch twice.
    return list(dict.fromkeys(branches))


def _claimed_canonical_name(marker: Alias, name: Any) -> str | None:
    """Return the canonical name an ``Alias`` claims without accepting, or None.

    With ``accept_canonical=False`` the engine still reserves the canonical name
    for the alias: input under it is dropped, never validated and never
    required. So a document has to let that name through with any value, which
    a closed object only does when the name is declared as an open property.

    An alias that spells the canonical name accepts it after all, so nothing is
    claimed. Names are compared with ``str``'s own equality, which also reads a
    ``StrEnum`` member by its value and runs no code of a subclass.
    """
    if marker.accept_canonical or not isinstance(name, str):
        return None

    for alias in marker.input_names:
        # An alias may be wrapped in a marker, which the engine reads by its key.
        spelling = resolve_key(alias).key
        if isinstance(spelling, str) and str.__eq__(spelling, name) is True:
            return None

    return name


def _demands_presence(marker: Any, *, required_default: bool) -> bool:
    """Whether a key demands presence, given its marker and the schema's policy.

    This mirrors the engine's own rule (``_compile.py``, the mapping compiler). A
    ``Required`` marker demands presence unless it carries a default: the engine
    fills a defaulted key in when it is absent, so the mapping accepts input
    without it, and emitting ``required`` for it would reject what the mapping
    accepts. Under a schema-wide ``required=True`` every other key is demanded
    too, including a bare key, a bare ``Marker`` and any custom ``Marker``
    subclass, except the kinds that opt out: ``Optional`` (and so ``Inclusive`` and
    ``Exclusive``, which derive from it), ``Remove``, ``Forbidden``, and ``Alias``,
    which carries its own ``required`` flag and is handled by its own branch in each encoder.

    Only the *presence* of a factory is consulted, never what it returns. A factory
    may decline (return an ``Undefined``), and it may decline this time and yield a
    value the next, so a document built from one sample of it could demand a key the
    very next validation fills in. Declining is reported under ``strict`` instead,
    where a false alarm costs nothing and a wrong document costs correctness.
    """
    if isinstance(marker, Required):
        return isinstance(marker.default, Undefined)
    if isinstance(marker, Optional | Remove | Forbidden | Alias):
        return False
    return required_default


# The equality of the builtins that never compare equal to a ``str``, and the
# identity equality of ``object`` that a plain ``Enum`` member keeps.
_NAMELESS_EQUALITY = frozenset(
    {
        object.__eq__,
        type(None).__eq__,
        int.__eq__,
        float.__eq__,
        complex.__eq__,
        bytes.__eq__,
        tuple.__eq__,
        frozenset.__eq__,
    },
)


def _is_shape_key(key: Any) -> bool:
    """Whether a mapping key matches property names by shape rather than by name.

    A type or a callable checks each name. So does, for an encoder, a literal
    that is not a ``str`` but may still equal one: ``UserString("a")`` hashes and
    compares like ``"a"``, so the engine's literal lookup finds it under that
    name. Which names such a key equals is its own ``__eq__``'s answer, user code
    the encoder does not run, so it is read as a key that may take any name, the
    side that never narrows. Only a literal whose class keeps the equality of a
    builtin that never equals a ``str`` (an ``int``, ``None``, a tuple, a plain
    ``Enum`` member) is known to match no name at all.

    A ``str`` is never asked: it is a ``KeyKind.NAME``, sorted out first.
    """
    return (
        isinstance(key, type)
        or callable(key)
        or type(key).__eq__ not in _NAMELESS_EQUALITY
    )
