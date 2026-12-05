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
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Generator

from probatio._compile import MRO_OF, NAMESPACE_OF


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

# The builtins a schema is mostly made of. Their instances have no ``__dict__``
# and the classes take no new attributes, so neither the classes nor their
# instances can carry the hook, and the encoders skip the lookup for them on
# the hot path.
_PLAIN_TYPES = frozenset(
    {str, int, float, bool, type(None), dict, list, tuple, set, frozenset, object}
)


@dataclass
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
    their code. ``answers`` holds what the serializer said
    about such a node, asked once, so the checks that look ahead and the
    rendering after them agree, and the serializer sees the node once. ``read``
    holds what ``description_of`` answered for each node, worked out once: the
    hook may be a ``property`` that is costly, or builds a new schema on every
    read. ``active`` holds the nodes
    whose description is being rendered right now.
    """

    custom: Any = None
    carries: dict[int, tuple[Any, bool]] = field(default_factory=dict)
    classes: dict[int, tuple[type, bool, bool]] = field(default_factory=dict)
    answers: dict[int, tuple[Any, Any]] = field(default_factory=dict)
    read: dict[int, tuple[Any, Any]] = field(default_factory=dict)
    active: set[int] = field(default_factory=set)


# The descriptions of the active encoder call. Each encoder sets a fresh one on
# entry (see ``describing_scope``), so a call a custom serializer makes from
# inside another one reads the hook again rather than seeing the outer state.
_DESCRIPTIONS: contextvars.ContextVar[_Descriptions | None] = contextvars.ContextVar(
    "_DESCRIPTIONS", default=None
)


@contextmanager
def describing_scope(custom: Any = None) -> Generator[None]:
    """Give one encoder call its own record of the descriptions it reads.

    ``custom`` is the call's ``custom_serializer``, offered each node that may
    carry a description before that description is read.
    """
    token = _DESCRIPTIONS.set(_Descriptions(custom=custom))
    try:
        yield
    finally:
        _DESCRIPTIONS.reset(token)


def description_of(node: Any) -> Any:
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
    if kind in _PLAIN_TYPES or (kind is type and node in _PLAIN_TYPES):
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
    # rendered), so the answer is kept whatever it was, a claim or no hook
    # included.
    known = state.read.get(key)
    if known is None:
        known = (node, _description_in_call(state, node))
        state.read[key] = known

    return known[1]


def _description_in_call(state: _Descriptions, node: Any) -> Any:
    """Read a node's description in an encoder call, after the serializer's say."""
    if not _carries(state, node):
        return None

    if state.custom is not None and _answer(state, node) is not UNSUPPORTED:
        return None

    return _read_description(node)


def _carries(state: _Descriptions, node: Any) -> bool:
    """Whether ``node`` may carry ``__probatio_encode_as__``, running none of its code.

    A class used as a schema is read from its namespaces, which runs nothing.
    Anything else may have it in its own ``__dict__`` (a function's attribute),
    in its class or a base (a class attribute, a ``property``), or produce it from
    a ``__getattr__``. Nothing else can answer the read, so a node with none of
    those has no description, and its custom serializer answer is not held.

    What a class says is judged once per call, since most nodes share a handful
    of classes; only a node whose instances have a ``__dict__`` is looked at on
    its own.
    """
    if isinstance(node, type):
        known = state.carries.get(id(node))
        if known is None:
            known = (node, _read_description(node) is not None)
            state.carries[id(node)] = known
        return known[1]

    cls = type(node)
    by_class = state.classes.get(id(cls))
    if by_class is None:
        by_class = (cls, *_class_may_carry(cls))
        state.classes[id(cls)] = by_class

    _cls, in_class, has_own = by_class
    if in_class:
        return True
    if not has_own:
        return False

    try:
        own = object.__getattribute__(node, "__dict__")
    except (AttributeError, TypeError):
        return False

    return isinstance(own, dict) and _ENCODE_AS in own


def _class_may_carry(cls: type) -> tuple[bool, bool]:
    """Say whether a class gives its instances the hook, and whether they have a ``__dict__``."""
    in_class = any(
        _ENCODE_AS in namespace or "__getattr__" in namespace
        for namespace in map(NAMESPACE_OF.__get__, MRO_OF.__get__(cls))
    )
    return in_class, _DICT_OFFSET_OF.__get__(cls) != 0


def _answer(state: _Descriptions, node: Any) -> Any:
    """Ask the call's custom serializer about ``node`` once, and remember it."""
    known = state.answers.get(id(node))
    if known is None:
        known = (node, state.custom(node))
        state.answers[id(node)] = known

    return known[1]


def has_its_own_say(node: Any) -> bool:
    """Whether the custom serializer claims ``node``, or the node describes itself.

    For a wrapper the encoders would otherwise look straight through (a
    ``Schema``): either one decides what it renders as instead. A node that
    cannot carry a description is not asked about here, so the serializer sees
    it where it always did.
    """
    state = _DESCRIPTIONS.get()
    if (
        state is not None
        and state.custom is not None
        and _carries(state, node)
        and _answer(state, node) is not UNSUPPORTED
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
    if state is not None and state.custom is custom and _carries(state, node):
        result = _answer(state, node)
    else:
        result = custom(node)
    if result is UNSUPPORTED:
        return None

    return cast("dict[str, Any]", result)
