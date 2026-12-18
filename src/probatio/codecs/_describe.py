"""The ``__probatio_encode_as__`` hook, and the custom serializer's first say.

A callable may carry ``__probatio_encode_as__``, a Probatio schema the encoders
render in its place (ADR-019). Reading it is user code, and so is the
``custom_serializer`` that gets the first say on every node, so both are asked
here, once per node per encoder call, and the answers kept for the call. Every
codec, and the mapping-key reader they share, asks through this module, so the
checks that look at a node ahead of rendering it agree with the rendering.
"""

from __future__ import annotations

import contextvars
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Generator

from probatio._compile import (
    MRO_OF,
    NAMESPACE_OF,
    container_from_annotation,
    is_parameterized_container,
)


class _Unsupported:
    """Sentinel a custom serializer returns to defer to the default handling."""

    def __repr__(self) -> str:
        """Render clearly in debug output."""
        return "UNSUPPORTED"


# Returned from a ``custom_serializer`` to mean "I do not handle this node, fall
# back to the default". Shared by ``to_field_list`` and ``to_openapi``.
UNSUPPORTED = _Unsupported()


_ENCODE_AS = "__probatio_encode_as__"

# Where a class keeps its instances' ``__dict__``, read through ``type``'s own
# descriptor like ``MRO_OF``; zero means they have none.
_DICT_OFFSET_OF = type.__dict__["__dictoffset__"]

# A type's flags, read through ``type``'s own descriptor, and the one saying no
# attribute can be set on it (``Py_TPFLAGS_IMMUTABLETYPE``).
_FLAGS_OF = type.__dict__["__flags__"]
_IMMUTABLE_TYPE = 1 << 8

# The builtins a schema is mostly made of. Their instances have no ``__dict__``
# and the classes take no new attributes, so neither the classes nor their
# instances can carry the hook, and the encoders skip the lookup for them on
# the hot path. Held by ``id()``: a metaclass may make its classes unhashable,
# and looking such a class up in a set of the classes themselves would raise.
_PLAIN_TYPES = frozenset(
    id(plain)
    for plain in (
        str,
        int,
        float,
        bool,
        type(None),
        dict,
        list,
        tuple,
        set,
        frozenset,
        object,
    )
)


_TAKEN = object()


# What Probatio's own classes say about the hook, kept across encoder calls (see
# ``_remember``). Keyed by ``id()`` like the per-call records, holding the
# class so the ``id()`` stays its own: one for a class used as a schema, one
# for the class of an instance.
_LASTING_CLASSES: dict[int, tuple[Any, bool]] = {}
_LASTING_INSTANCES: dict[int, tuple[type, bool, bool]] = {}


@dataclass(slots=True)
class _Answer:
    """What the custom serializer said about one node, kept for one encoder call."""

    node: Any
    claimed: bool
    # The rendering it gave, until a rendering takes it; ``_TAKEN`` after.
    rendering: Any


class _Descriptions:
    """What one encoder call learned about the ``__probatio_encode_as__`` hook.

    Everything here is keyed by ``id()``, since a schema node may be unhashable,
    and holds the node beside what was learned, so the node stays alive and its
    ``id()`` cannot be handed to another object while the call runs.

    ``custom`` is the call's ``custom_serializer``. It gets the first say on a
    node, before the node's description is read: a node it claims is rendered
    by it alone, so its description must not matter, even when reading it would
    raise. ``carries`` says whether a class used as a schema holds the hook, and
    ``classes`` whether instances of a class may, judged without running any of
    their code. ``answers`` holds what the serializer said about such a node,
    asked once, so the checks that look ahead and the rendering after them
    agree, and the serializer sees the node once. The answer itself goes to
    the first rendering only, and a second rendering of the same node asks
    again for its own, as it would without the hook. ``read``
    holds what ``description_of`` answered for each node, worked out once: the
    hook may be a ``property`` that is costly, or builds a new schema on every
    read. ``active`` holds the nodes whose description is being rendered
    right now. ``containers`` holds the schema each parameterized container
    translated to, per extra policy (see ``container_schema``).

    It is its own scope: entering it makes it the active call's record, and
    leaving restores the one before. One object, built and entered once per
    encoder call, so a small schema pays little for it.
    """

    __slots__ = (
        "_token",
        "active",
        "answers",
        "carries",
        "classes",
        "containers",
        "custom",
        "read",
    )

    def __init__(self, custom: Any = None) -> None:
        """Start an empty record for a call with this ``custom_serializer``."""
        self.custom = custom
        self.carries: dict[int, tuple[Any, bool]] = {}
        self.classes: dict[int, tuple[type, bool, bool]] = {}
        self.answers: dict[int, _Answer] = {}
        self.read: dict[int, tuple[Any, Any]] = {}
        self.active: set[int] = set()
        self.containers: dict[tuple[int, int], tuple[Any, Any, Any]] = {}

    def __enter__(self) -> None:
        """Make this the active call's record."""
        self._token = _DESCRIPTIONS.set(self)

    def __exit__(self, *_exc: object) -> None:
        """Restore whatever record was in force before."""
        _DESCRIPTIONS.reset(self._token)


# The descriptions of the active encoder call. Each encoder sets a fresh one on
# entry (see ``describing_scope``), so a call a custom serializer makes from
# inside another one reads the hook again rather than seeing the outer state.
_DESCRIPTIONS: contextvars.ContextVar[_Descriptions | None] = contextvars.ContextVar(
    "_DESCRIPTIONS", default=None
)


def describing_scope(custom: Any = None) -> _Descriptions:
    """Give one encoder call its own record of the descriptions it reads.

    ``custom`` is the call's ``custom_serializer``, offered each node that may
    carry a description before that description is read.
    """
    return _Descriptions(custom)


def description_of(node: Any) -> Any:  # noqa: PLR0911 - fast paths first, on the hot path
    """Return the schema ``node`` asks the encoders to render in its place, or None.

    That is the node's ``__probatio_encode_as__`` (see ``EncodeAsHook``). A node
    the custom serializer claims has none: the serializer is asked first, and
    its answer stands without the description ever being read. A node whose
    description is being rendered has none until that is done: a description
    that holds its own node, directly or through a cycle of described
    callables, then renders that node as the opaque callable it is, instead of
    looping.
    """
    kind = type(node)
    if id(kind) in _PLAIN_TYPES or (kind is type and id(node) in _PLAIN_TYPES):
        return None

    # The common node: an instance of a class whose say is known for good (see
    # ``_remember``), answered before any per-call bookkeeping.
    by_class = _LASTING_INSTANCES.get(id(kind))
    if by_class is not None and not by_class[1]:
        if not by_class[2]:
            return None

        # Neither Probatio's classes nor a builtin hide the ``__dict__``.
        if _ENCODE_AS not in object.__getattribute__(node, "__dict__"):
            return None

    state = _DESCRIPTIONS.get()
    if state is None:
        # Outside an encoder call there is no serializer, and nothing to
        # remember the answer for.
        return _read_description(node)

    key = id(node)
    if key in state.active:
        return None

    # Most nodes are asked several times in one call (looked ahead at, then
    # rendered), so an answer that took reading the hook, or asking the
    # serializer, is kept whatever it was. One that can carry no hook is
    # answered faster than it could be looked up.
    known = state.read.get(key)
    if known is not None:
        return known[1]

    if not _carries(state, node):
        return None

    if state.custom is not None and _answer(state, node).claimed:
        description = None
    else:
        description = _read_description(node)

    state.read[key] = (node, description)
    return description


def container_schema(node: Any, extra: Any) -> Any:
    """Return the schema a parameterized container validates as, or ``node`` itself.

    ``list[int]`` validates as ``[int]`` (see ``container_from_annotation``), so
    the encoders render it, and the checks ahead of rendering read it, as that.
    The translation builds new schema objects, so it is kept for the call: the
    checks and the rendering then see the same ones, and a custom serializer is
    asked about each of them once.
    """
    if not is_parameterized_container(node):
        return node

    state = _DESCRIPTIONS.get()
    if state is None:
        return container_from_annotation(node, extra)

    key = (id(node), id(extra))
    known = state.containers.get(key)
    if known is None:
        known = (node, extra, container_from_annotation(node, extra))
        state.containers[key] = known

    return known[2]


def _carries(state: _Descriptions, node: Any) -> bool:
    """Whether ``node`` may carry ``__probatio_encode_as__``, running none of its code.

    A class used as a schema is read from its namespaces, which runs nothing.
    Anything else may have it in its own ``__dict__`` (a function's attribute),
    in its class or a base (a class attribute, a ``property``), or produce it from
    a ``__getattr__`` or its own ``__getattribute__``. Nothing else can answer
    the read, so a node with none of those has no description, and its custom
    serializer answer is not held.

    What a class says is judged once per call, since most nodes share a handful
    of classes; only a node whose instances have a ``__dict__`` is looked at on
    its own.
    """
    if isinstance(node, type):
        known = _LASTING_CLASSES.get(id(node)) or state.carries.get(id(node))
        if known is None:
            known = (node, _read_description(node) is not None)
            _remember(state.carries, _LASTING_CLASSES, node, known)
        return known[1]

    cls = type(node)
    by_class = _LASTING_INSTANCES.get(id(cls)) or state.classes.get(id(cls))
    if by_class is None:
        by_class = (cls, *_class_may_carry(cls))
        _remember(state.classes, _LASTING_INSTANCES, cls, by_class)

    _cls, in_class, has_own = by_class
    if in_class:
        return True
    if not has_own:
        return False

    return _ENCODE_AS in _own_dict(node)


def _own_dict(node: Any) -> dict[str, Any] | tuple[()]:
    """Return a node's own ``__dict__``, or an empty stand-in when it hides it."""
    try:
        own = object.__getattribute__(node, "__dict__")
    except (AttributeError, TypeError):
        return ()

    return own if isinstance(own, dict) else ()


def _remember(
    per_call: dict[int, Any], lasting: dict[int, Any], cls: type, answer: Any
) -> None:
    """Keep what a class says for this call, or for good when it cannot change.

    An immutable type (a builtin, like a function's) takes no new attribute,
    so what it says holds forever. Probatio's own classes never set the hook in
    their namespaces, and nothing in Probatio patches it onto them, so what they
    say is kept across calls too: reading the namespaces again on every call is
    most of what the hook costs the encoders. Someone patching the hook onto a
    Probatio class after it was first encoded goes unseen; set it on an
    instance, or a subclass, instead. A subclass is a class of its own, judged
    on every call like any other.
    """
    if _FLAGS_OF.__get__(cls) & _IMMUTABLE_TYPE or defined_by_probatio(cls):
        lasting[id(cls)] = answer
    else:
        per_call[id(cls)] = answer


def defined_by_probatio(cls: type) -> bool:
    """Whether a class is defined inside the ``probatio`` package."""
    module = NAMESPACE_OF.__get__(cls).get("__module__")
    # An exact ``str``: a subclass could answer the comparisons below itself.
    return type(module) is str and (
        module == "probatio" or module.startswith("probatio.")
    )


def _class_may_carry(cls: type) -> tuple[bool, bool]:
    """Say whether a class gives its instances the hook, and whether they have a ``__dict__``.

    A class with its own ``__getattribute__`` may hand the read on, the way a
    bound method reads its function's attributes and a proxy reads its
    target's, so its instances are read too.
    """
    in_class = any(
        _ENCODE_AS in namespace
        or "__getattr__" in namespace
        or (klass is not object and "__getattribute__" in namespace)
        for klass in MRO_OF.__get__(cls)
        for namespace in (NAMESPACE_OF.__get__(klass),)
    )
    return in_class, _DICT_OFFSET_OF.__get__(cls) != 0


def _answer(state: _Descriptions, node: Any) -> _Answer:
    """Ask the call's custom serializer about ``node`` once, and remember it."""
    known = state.answers.get(id(node))
    if known is None:
        rendering = state.custom(node)
        known = _Answer(node, rendering is not UNSUPPORTED, rendering)
        state.answers[id(node)] = known

    return known


def claimed(node: Any) -> bool:
    """Tell whether the custom serializer claims ``node``, when it may describe itself.

    Only such a node is offered to the serializer before it is unwrapped, so
    only such a node can stop the encoders from looking inside it. The
    serializer is asked once, and its answer is kept for when the node is
    rendered (see ``custom_field``).
    """
    state = _DESCRIPTIONS.get()
    if state is None or state.custom is None or not _carries(state, node):
        return False

    return _answer(state, node).claimed


def claimed_ahead(node: Any) -> bool:
    """Tell whether the custom serializer claims ``node``, before it is rendered.

    For a check that has to look inside a node before rendering it, like
    whether it converts the value. Any node may be asked, not only one that may
    describe itself. The serializer is asked once, and its answer is kept for
    when the node is rendered (see ``custom_field``), so it still sees the
    node once.
    """
    state = _DESCRIPTIONS.get()
    if state is None or state.custom is None:
        return False

    return _answer(state, node).claimed


def has_its_own_say(node: Any) -> bool:
    """Whether the custom serializer claims ``node``, or the node describes itself.

    For a wrapper the encoders would otherwise look straight through (a
    ``Schema``): either one decides what it renders as instead. A node that
    cannot carry a description is not asked about here, so the serializer sees
    it where it always did, unless it was asked ahead already (see
    ``claimed_ahead``): then its answer is known, and a claim stands.
    """
    state = _DESCRIPTIONS.get()
    if (
        state is not None
        and state.custom is not None
        and (id(node) in state.answers or _carries(state, node))
        and _answer(state, node).claimed
    ):
        return True

    return description_of(node) is not None


def _read_description(node: Any) -> Any:
    """Read ``__probatio_encode_as__`` off a node, the way the hook is defined.

    A class used as a schema only counts a value it, or a base, sets in its own
    namespace: a metaclass attribute describes the classes, not this one. A
    ``property`` there is for the instances, so on the class itself it is no
    description. The namespaces are read through ``type``'s own descriptors,
    so no hook of the class or its metaclass runs.
    """
    if not isinstance(node, type):
        return getattr(node, _ENCODE_AS, None)

    for klass in MRO_OF.__get__(node):
        namespace = NAMESPACE_OF.__get__(klass)
        if _ENCODE_AS in namespace:
            value = namespace[_ENCODE_AS]
            return None if isinstance(value, property) else value

    return None


@contextmanager
def describing(node: Any) -> Generator[None]:
    """Mark ``node`` as having its description rendered, until the block ends."""
    state = _DESCRIPTIONS.get()
    if state is None:
        with describing_scope(), describing(node):
            yield
        return

    active = state.active
    key = id(node)
    active.add(key)
    try:
        yield
    finally:
        active.discard(key)


@contextmanager
def describing_all(nodes: tuple[Any, ...]) -> Generator[None]:
    """Mark each of ``nodes`` as having its description rendered, until the block ends."""
    if not nodes:
        yield
        return

    with ExitStack() as stack:
        for node in nodes:
            stack.enter_context(describing(node))
        yield


@contextmanager
def describing_chain(node: Any) -> Generator[None]:
    """Mark ``node`` and each description down from it, until the block ends.

    For a node rendered by what it ends in rather than one step at a time (a
    leading ``EnsureList`` an ``All`` reads ahead), so a description further
    down that holds one of them still finds it opaque.
    """
    with ExitStack() as stack:
        seen: set[int] = set()
        while id(node) not in seen:
            description = description_of(node)
            if description is None:
                break

            seen.add(id(node))
            stack.enter_context(describing(node))
            node = description

        yield


def encoded_as(node: Any) -> Any:
    """Return what the encoders render in place of ``node``.

    The description of its description, and so on, down to a node with none.
    For the checks that look at a node before rendering it (is this an
    ``EnsureList``, does it drop keys), so they see what the document will hold.
    Rendering goes through ``description_of`` instead, one step at a time, so a
    custom serializer is offered every node on the way. A cycle stops at the
    first node seen twice, which renders opaque.
    """
    description = description_of(node)
    if description is None:
        # The common case, answered without setting up the cycle check.
        return node

    seen = {id(node)}
    node = description
    while id(node) not in seen:
        description = description_of(node)
        if description is None:
            return node

        seen.add(id(node))
        node = description

    return node


def claimed_on_the_way(node: Any, custom: Any) -> dict[str, Any] | None:
    """Offer the custom hook ``node`` and each description down from it, in turn.

    Returns the first answer it gives, or None when it defers on all of them.
    Each node is offered once, as rendering would.
    """
    seen: set[int] = set()
    while id(node) not in seen:
        claimed = custom_field(node, custom)
        if claimed is not None:
            return claimed

        description = description_of(node)
        if description is None:
            return None

        seen.add(id(node))
        node = description

    return None


def custom_field(node: Any, custom: Any) -> dict[str, Any] | None:
    """Return what the custom hook renders for this node, or None if it defers.

    Shared so every codec asks the hook the same way, and asks it once. A node
    that may carry a description was asked already, or is asked now and the
    answer kept, so its description is only read when the hook defers (see
    ``description_of``).
    """
    if custom is None:
        return None

    state = _DESCRIPTIONS.get()
    # A node asked ahead (see ``claimed_ahead``) has its answer kept too.
    if (
        state is not None
        and state.custom is custom
        and (id(node) in state.answers or _carries(state, node))
    ):
        known = _answer(state, node)
        if not known.claimed:
            return None

        result, known.rendering = known.rendering, _TAKEN
        if result is _TAKEN:
            result = custom(node)
    else:
        result = custom(node)
    if result is UNSUPPORTED:
        return None

    return cast("dict[str, Any]", _detached(result))


def _detached(rendering: Any) -> Any:
    """Copy the dicts, lists and tuples of a custom serializer's answer, all the way down.

    The encoders annotate what they render: a key's ``default`` and
    ``description``, a ``nullable``, a field's ``name``. A serializer may hand
    out the same dict every time, or one it keeps for itself, and it must not
    see that dict change, so the encoders work on their own copy. Only the
    containers are copied; any other value is the serializer's to share.
    """
    if isinstance(rendering, dict):
        return {key: _detached(value) for key, value in rendering.items()}
    if isinstance(rendering, list):
        return [_detached(item) for item in rendering]
    if isinstance(rendering, tuple):
        # A tuple dumps as a JSON array, so its dicts are rendered into too.
        return tuple(_detached(item) for item in rendering)

    return rendering
