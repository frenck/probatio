"""Generate flat, specialized validators for simple mapping and sequence schemas.

This is the compiled variant (the ``compile`` flag, :meth:`Schema.compile`, and the
``AUTO`` policy that compiles a schema once it proves hot). ``compile_mapping``
unrolls the generic per-key loop of ``_MappingValidator`` into straight-line code
specialized to one schema's keys, inlining the common value checks and reusing the
already-compiled value validators for the rest. A mapping nested inline as a value
is generated along with it, and for a dataclass the same function also builds the
instance. ``compile_sequence`` does the same for a single-element list schema.
Every piece of generated code, the trusted dataclass constructor included, runs
through ``define_function``.

It is deliberately *safe by construction*. The generated function is a fast
**success** path only: on the first sign of any failure (a missing required key
that no default fills, a type mismatch, a value validator raising, an unexpected
key), it raises ``_Bail`` and the caller re-runs the original interpreted
``_MappingValidator``, which produces the exact errors, paths, codes, and order.
Valid data, the overwhelming common case, stays on the fast path, bar the few
values the generated code defers on (a float for ``Coerce(int)``, say). Only a
bail pays the interpreted re-run, and bails are not the hot path. So the compiled and interpreted schemas return the same value and raise the
same error, and the generator only has to get the *happy* path right.

The one observable seam is side effects on a bail. The fast path runs fields
optimistically, so a validator or ``default`` factory that already ran before some
later field bails runs a second time in the interpreted re-run, and so does a
marker's ``default`` read (a property computing it). For pure validators
the value and the error are still identical; only the count of calls differs, and
only when the fast path bails. Probatio's own validators are pure, so this is
invisible for them; a user validator or default factory that mutates state should
be pure too, the same expectation the interpreted engine already leans on.

A failure deep in nested mappings runs the interpreted engine once, from the
outermost function. That holds for a nested ``Schema`` too: the enclosing schema
holds its interpreted engine, the same as an inline dict, and generates it along
with itself.

Keys are string literals: an exact ``str``, or a ``str`` subclass that keeps the
``str`` hash and equality, such as a ``StrEnum`` member. Such a member is bound into
the namespace by name, since its ``repr`` is not source. A literal ``Remove`` key
validates its value and is dropped; a value it rejects bails, because the extra-key
policy decides what happens to it. ``Exclusive`` and ``Inclusive`` groups are
counted after the keys, and a group that does not hold bails.

Anything it does not handle makes ``compile_mapping`` or ``compile_sequence``
return ``None``, and the schema stays interpreted: a key that is not a string
literal (a type, a callable, an ``int``, a ``str`` subclass with its own equality
or hash), an ``Exclusive`` group with a default, a ``Remove`` that is also
required, defaulted, or grouped, or that matches by type, two candidates for one
key, aliases, ``Forbidden``, complex keys, ``Self`` recursion or a value that can
reach a recursive ``$ref``, an ``ALLOW_EXTRA`` dataclass, a dataclass with a
``StrEnum`` key, a ``Remove``, or a group (those compile in a plain mapping only),
and a sequence whose schema is not a single element that inlines.
"""

from __future__ import annotations

import itertools
import linecache
import sys
import threading
import weakref
from contextvars import ContextVar
from enum import Enum
from functools import lru_cache
from math import isfinite
from types import CodeType
from typing import TYPE_CHECKING, Any, cast

from probatio import _compile
from probatio._engine import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    _MappingValidator,
    _SequenceValidator,
    stores_its_default,
)
from probatio._protocols import child_schemas
from probatio.error import Invalid
from probatio.markers import Undefined

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from probatio._engine import _Candidate

    _Emitter = Callable[[Any, dict[str, Any], str], "list[str] | None"]

# A missing key, distinct from any real value (a key whose value is ``None`` is
# present). Module-level so every generated function shares it by identity.
_MISSING = object()


class _Bail(Exception):  # noqa: N818 - a control-flow signal, not an error
    """Raised inside the fast path to fall back to the interpreted validator."""


# Every dict method the engine (``items`` on the input, ``__setitem__`` on the
# result) or the generated mapping code (the rest) calls on the input or the result,
# plus what runs around those calls: attribute lookup, and the constructor that
# builds the result. A subclass that overrides none of them behaves exactly like a
# dict to both, so the generated code can serve it. Keeping dict's own constructor
# also means the result starts empty and building it has no side effects, so building
# it again when the engine takes over is invisible.
_OBSERVED_DICT_METHODS = (
    "__contains__",
    "__getattribute__",
    "__init__",
    "__new__",
    "__delitem__",
    "__getitem__",
    "__iter__",
    "__len__",
    "__setitem__",
    "get",
    "items",
    "keys",
    "update",
    "values",
)

# The ids of the classes ``_is_plain_dict_subclass`` has judged, each with a weak
# reference to its class, and the ids of those it found plain. Keyed by ``id`` so
# neither holds a reference to the class: the weak reference drops the entries when
# the class goes, before its id can be handed to a new one. A plain dict keyed by
# the class would keep every class it ever saw alive, dynamically created ones
# included, and a ``WeakKeyDictionary`` builds a weak reference on every lookup.
# A set of ids is the cheapest membership test the generated code can make inline.
_JUDGED_CLASSES: dict[int, weakref.ref[type]] = {}
_PLAIN_DICT_SUBCLASS_IDS: set[int] = set()


# A class's MRO and namespace, read through ``type``'s own descriptors: a metaclass
# can intercept ``cls.__mro__`` or ``vars(cls)``, but not these.
_CLASS_MRO = type.__dict__["__mro__"]
_CLASS_NAMESPACE = type.__dict__["__dict__"]


def _defined_by(cls: type, name: str) -> type | None:
    """Return the class in ``cls``'s MRO whose own namespace provides ``name``.

    This is the class attribute lookup finds the name on, without running that
    lookup: a descriptor or a metaclass hook stays a plain namespace entry here.
    """
    mro: tuple[type, ...] = _CLASS_MRO.__get__(cls)
    for base in mro:
        namespace: Mapping[str, object] = _CLASS_NAMESPACE.__get__(base)
        if name in namespace:
            return base
    return None


def _is_plain_dict_subclass(cls: type) -> bool:
    """Report whether ``cls`` is a dict subclass the generated mapping code can serve.

    That is one where every dict method either side observes still resolves to
    ``dict`` (or ``object``, for the ones dict inherits), whether an override sits
    ahead of ``dict`` in the MRO or in a mixin after it, and a descriptor (a
    ``staticmethod``, say) counts as the override it is. It also has no
    ``__missing__`` (which would turn a missing key into a value), no ``__del__``
    (which would see the instance thrown away when the engine takes over), and a
    metaclass whose ``__call__`` is ``type``'s own. Every class is compared by
    identity, so a class claiming to equal ``dict`` gains nothing. Anything else, an
    ``OrderedDict``, a ``defaultdict``, a ``Counter``, is left to the engine.

    The verdict is per class and cached. A dict method assigned onto the class after
    its first validation, or onto a single instance, is not seen; checking for that
    would cost every call, for code that redefines what a dict is behind its back.
    """
    key = id(cls)
    if key in _PLAIN_DICT_SUBCLASS_IDS:
        return True
    if key in _JUDGED_CLASSES:
        return False

    verdict = (
        any(base is dict for base in _CLASS_MRO.__get__(cls))
        and _defined_by(cls, "__missing__") is None
        and _defined_by(cls, "__del__") is None
        and _defined_by(type(cls), "__call__") is type
        and all(
            (owner := _defined_by(cls, name)) is dict or owner is object
            for name in _OBSERVED_DICT_METHODS
        )
    )

    # The callback binds what it needs up front: it may run at interpreter exit,
    # after the module globals are gone.
    forget_judged = _JUDGED_CLASSES.pop
    forget_plain = _PLAIN_DICT_SUBCLASS_IDS.discard

    def forget(_ref: weakref.ref[type]) -> None:
        forget_judged(key, None)
        forget_plain(key)

    _JUDGED_CLASSES[key] = weakref.ref(cls, forget)
    if verdict:
        _PLAIN_DICT_SUBCLASS_IDS.add(key)
    return verdict


# Every compiled source gets a filename of its own, so a traceback tells generated
# sources apart. A counter rather than a hash of the source: a source compiled again
# after the cache evicted it gets a new name, so the finalizer of an old ``linecache``
# entry can never remove the new one.
_FILENAME_NUMBERS = itertools.count(1)
_FILENAME_LOCK = threading.Lock()


def _registers_source() -> bool:
    """Report whether generated source goes into ``linecache`` (development mode)."""
    return sys.flags.dev_mode


def _forget_source(filename: str) -> None:
    """Drop a generated source from ``linecache`` once nothing can run it anymore."""
    linecache.cache.pop(filename, None)


def _register_source(source: str, filename: str, module_code: CodeType) -> None:
    """Put generated source in ``linecache`` for as long as its function can run.

    Then tracebacks show the generated lines and ``inspect.getsource`` reads them.
    The entry carries no modification time, which ``linecache.checkcache`` takes as
    "not a file on disk" and leaves alone. It lives as long as the generated
    function's code object: the code cache holds that, and so does every function
    built from it, long after an eviction. A finalizer on it removes the entry when
    the last one goes.
    """
    lines = source.splitlines(keepends=True)
    lines[-1] += "\n"
    linecache.cache[filename] = (len(source), None, lines, filename)

    # Each generated module defines exactly one function, whose code object is the
    # one code constant of the module.
    function_code = next(
        const for const in module_code.co_consts if isinstance(const, CodeType)
    )
    # Not run at interpreter exit: the cache goes away with the process anyway.
    weakref.finalize(function_code, _forget_source, filename).atexit = False


@lru_cache(maxsize=512)
def _compile_source(source: str) -> CodeType:
    """Compile generated source to a code object, cached by the source text.

    Byte-compiling the source is the bulk of generation cost (around 85% of it), and
    schemas of the same shape (same keys in the same order, same validator kinds)
    generate byte-identical source. So caching the code object lets every later
    same-shape schema skip the compile and only bind a fresh namespace at ``exec``
    time, which is cheap. The cache is bounded, so an unusual churn of unique shapes
    evicts the oldest rather than growing without bound, and same-shape schemas now
    share one code object instead of each holding its own.

    In Python's development mode (``python -X dev``) the source is also registered
    in ``linecache``, so tracebacks and ``inspect.getsource`` show the generated
    lines. It is off otherwise because the lines cost about twice the code object's
    memory, for every distinct source a process generates.

    Two threads missing the cache on the same source at once both compile it, each
    under its own filename, and only one result is cached. The other is still a
    complete code object; it is just not shared.
    """
    with _FILENAME_LOCK:
        filename = f"<probatio-generated-{next(_FILENAME_NUMBERS)}>"
    module_code = compile(source, filename, "exec")

    if _registers_source():
        _register_source(source, filename, module_code)
    return module_code


def define_function(
    source: str, namespace: dict[str, Any], name: str
) -> Callable[..., Any]:
    """Run generated source in ``namespace`` and return the function it defines.

    The one place generated code is executed. The source must define exactly one
    function, named ``name``, and nothing else. Its globals are ``namespace``, so
    everything the source refers to beyond builtins has to be bound there first.
    """
    exec(_compile_source(source), namespace)  # noqa: S102 - generated from a trusted schema
    return namespace[name]  # type: ignore[no-any-return]


# How many list loops and ``Maybe`` guards inline code nests, one inside the other.
# Python allows 20 statically nested blocks in a function; this leaves room for the
# blocks around a field and the ``try`` a nested call sits in.
_INLINE_DEPTH_LIMIT = 10
_INLINE_DEPTH: ContextVar[int] = ContextVar("_INLINE_DEPTH", default=0)

# The widest ``int`` a numeric bound is written into generated source as. Python
# refuses to convert an ``int`` of more than 4300 digits to text or back
# (``sys.set_int_max_str_digits``), so ``repr`` of such a bound raises a
# ``ValueError`` in the middle of generation. Far below that limit, and far above
# any bound that is a real length or range; a wider one is bound by name instead.
_MAX_LITERAL_BITS = 128

# The containers a schema declaration nests its children in. A tuple of types, not
# ``list | tuple | ...``: building that union on every visit costs more than the
# rest of the visit put together.
_COLLECTIONS = (list, tuple, set, frozenset)


def _reaches_recursive_ref(values: list[Any]) -> bool:
    """Report whether any of a mapping's value schemas can reach a recursive ``$ref``.

    A recursive reference validates by re-entering a schema it sits inside. A mapping
    on that loop must stay interpreted, the way ``Self`` recursion does. Generated,
    it calls the loop as an opaque validator, so a failure deep in the data bails at
    every level and each bail re-validates the whole subtree below it: twice the work
    per level of nesting, which is exponential in a depth the data chooses.

    So the walk follows everything a value can call into, not just the values the
    generator would inline: nested mappings and sequences, a nested ``Schema``, and
    the children any wrapper exposes through ``child_schemas`` (a
    combinator, ``Maybe``, ``Msg``, the JSON Schema decoder's own wrappers). Missing
    one hides the reference again. It stops at the reference itself, so it never
    walks around the loop. The decoder marks every reference, not only one that
    closes a loop (see ``_DeferredRef``).

    Iterative, with a seen set, so a long or shared declaration costs one visit per
    node and never the Python stack.
    """
    schema_cls = _compile._SCHEMA_CLS  # noqa: SLF001
    pending = list(values)
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        # A type is a leaf, and by far the most common one: a type check holds no
        # reference (a validator class used as a schema has an unbound hook, too).
        if isinstance(node, type) or id(node) in seen:
            continue
        seen.add(id(node))

        if isinstance(node, dict):
            pending.extend(node.keys())
            pending.extend(node.values())
        elif isinstance(node, _COLLECTIONS):
            pending.extend(node)
        elif getattr(node, "_probatio_recursive_ref", False):
            return True
        elif isinstance(node, schema_cls):
            pending.append(node.schema)
        else:
            pending.extend(child_schemas(node))

    return False


def _is_string_key(key: Any) -> bool:
    """Report whether ``key`` matches input keys exactly the way a plain ``str`` does.

    An exact ``str`` does, of course. So does a ``str`` subclass that keeps the
    ``str`` hash and equality, which covers a ``StrEnum`` member: the engine finds
    it with a dict lookup, so ``"turn_on"`` in the input finds ``Svc.TURN_ON`` in
    the schema, and the generated lookups do the same. A subclass that brings its
    own ``__eq__`` or ``__hash__`` could match differently from one lookup to the
    next, so it stays interpreted.
    """
    if type(key) is str:
        return True

    # ``Any``, because the class attributes are compared as plain objects here.
    key_type: Any = type(key)
    return (
        isinstance(key, str)
        and key_type.__eq__ is str.__eq__
        and key_type.__hash__ is str.__hash__
    )


def _is_generatable(validator: _MappingValidator, *, constructing: bool) -> bool:
    """Report whether ``validator`` is the simple mapping shape the generator handles.

    ``constructing`` is the fused dataclass path. It splats every key into the
    constructor as a keyword, so it takes only plain ``str`` keys, and leaves
    ``Remove`` and groups to the interpreted engine.
    """
    if validator._alias_lookup or validator._validators:  # noqa: SLF001
        return False
    # A callable policy decides per key at run time, which only the interpreted
    # engine asks; it is ruled out by type, so its ``__eq__`` is never consulted.
    extra = validator._extra  # noqa: SLF001
    if callable(extra) or extra not in (PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA):
        return False

    candidates = validator._candidates  # noqa: SLF001
    if not all(
        _is_generatable_candidate(candidate, constructing=constructing)
        for candidate in candidates
    ):
        return False

    # Every key is a string by now, so this cannot meet an unhashable one.
    # ``Remove`` hashes by identity, so ``{Remove("a"): int, "a": str}`` holds two
    # candidates for one key. The engine settles that by its own rules; a generated
    # block per candidate would not, so it stays interpreted.
    keys = {candidate.key_schema for candidate in candidates}
    if len(keys) != len(candidates):
        return False

    return not _reaches_recursive_ref(
        [candidate.value_schema for candidate in candidates]
    )


def _is_generatable_candidate(candidate: _Candidate, *, constructing: bool) -> bool:
    """Report whether the generator handles one key of a mapping."""
    if (
        not candidate.is_literal
        or candidate.forbidden
        or candidate.complex_keys is not None
        or candidate.alias_input_names
        or not _is_string_key(candidate.key_schema)
    ):
        return False

    grouped = (
        candidate.exclusive_group is not None or candidate.inclusive_group is not None
    )
    if constructing:
        # The key becomes a keyword argument, spelled from the key itself.
        return type(candidate.key_schema) is str and not (candidate.remove or grouped)

    if candidate.remove:
        # A literal ``Remove`` validates its value and drops the key. One that is
        # also required, defaulted, or grouped is a composition the generator does
        # not model.
        return (
            not candidate.required and candidate.default_marker is None and not grouped
        )

    if candidate.exclusive_group is not None:
        # An Exclusive default fills the group when it is empty, in a pass of its
        # own after every other default. Not modeled: a group with a default stays
        # interpreted, and so does a key in two groups at once.
        return candidate.default_marker is None and candidate.inclusive_group is None
    return True


def _inline_coerce(
    schema: Any, _namespace: dict[str, Any], _tag: str
) -> list[str] | None:
    """Inline a ``Coerce`` to int or float; leave the coerced value in ``_v``.

    An int (or float) passes through, a string is parsed, and anything else bails
    to the interpreted ``Coerce`` (which handles the rest, like a float-to-int
    truncation). The success cases produce exactly the same value ``Coerce`` would.
    The namespace and tag go unused: every emitter shares one signature, so the
    dispatch table can hold them all.
    """
    target = schema.type
    if target is int:
        return [
            "        if type(_v) is int:",
            "            pass",
            "        elif type(_v) is str:",
            "            try:",
            "                _v = int(_v)",
            "            except ValueError:",
            "                raise _Bail",
            "        else:",
            "            raise _Bail",
        ]
    if target is float:
        return [
            "        if type(_v) is float:",
            "            pass",
            "        elif type(_v) is int:",
            # An int past float's range raises OverflowError, which the
            # interpreted ``Coerce`` reports as invalid: let it.
            "            try:",
            "                _v = float(_v)",
            "            except OverflowError:",
            "                raise _Bail",
            "        elif type(_v) is str:",
            "            try:",
            "                _v = float(_v)",
            "            except ValueError:",
            "                raise _Bail",
            "        else:",
            "            raise _Bail",
        ]
    return None


def _emit_bound_check(
    fails: str, bound: float, namespace: dict[str, Any], name: str
) -> list[str]:
    """Emit a bail for when the ``fails`` comparison against a numeric bound holds.

    ``fails`` is the comparison with ``{bound}`` where the bound goes, like
    ``"_v < {bound}"``. A plain ``int`` or a finite ``float`` round-trips through
    ``repr``, so it is emitted as a constant and the comparison cannot raise.

    Anything else has no literal spelling: an infinity or NaN (``inf`` and ``nan``
    are not names), an ``int``/``float`` subclass such as an ``IntEnum`` member
    (``<Level.LOW: 1>`` is not even valid syntax), or an ``int`` too long to write
    out (see ``_MAX_LITERAL_BITS``). Those are bound into the namespace
    under ``name``, which keeps the comparison on the bound's own type, exactly as the
    interpreted validator compares it. A subclass may override that comparison and
    raise; the interpreted validator reports that as invalid, so the check bails on
    any exception rather than leak it.
    """
    is_literal_int = type(bound) is int and bound.bit_length() <= _MAX_LITERAL_BITS
    if is_literal_int or (type(bound) is float and isfinite(bound)):
        return [
            f"        if {fails.format(bound=repr(bound))}:",
            "            raise _Bail",
        ]

    namespace[name] = bound
    return [
        "        try:",
        f"            if {fails.format(bound=name)}:",
        "                raise _Bail",
        "        except Exception:",
        "            raise _Bail",
    ]


def _inline_range(
    schema: Any, namespace: dict[str, Any], tag: str, *, type_checked: bool = False
) -> list[str] | None:
    """Inline a numeric ``Range`` with numeric bounds; ``_v`` is unchanged.

    ``type_checked`` is the caller asserting ``_v`` is already known to be an
    ``int`` or ``float`` (an inlined ``Coerce`` just guaranteed it), so the type
    guard would be dead code and is skipped.
    """
    low, high = schema.min, schema.max
    if (low is not None and not isinstance(low, (int, float))) or (
        high is not None and not isinstance(high, (int, float))
    ):
        return None

    lines = (
        []
        if type_checked
        else ["        if type(_v) not in (int, float):", "            raise _Bail"]
    )
    if low is not None:
        op = ">=" if schema.min_included else ">"
        lines += _emit_bound_check(
            f"not (_v {op} {{bound}})", low, namespace, f"_rmin{tag}"
        )
    if high is not None:
        op = "<=" if schema.max_included else "<"
        lines += _emit_bound_check(
            f"not (_v {op} {{bound}})", high, namespace, f"_rmax{tag}"
        )
    return lines


def _inline_length(
    schema: Any, namespace: dict[str, Any], tag: str
) -> list[str] | None:
    """Inline a ``Length`` with integer bounds; ``_v`` is unchanged.

    With no bound set the value always passes, so nothing is emitted. A value whose
    ``len`` raises (no ``__len__``, or a user ``__len__`` that raises) bails to the
    interpreted ``Length``, which reports the real ``LengthInvalid``; an out-of-range
    length bails there too. A non-integer bound (unusual for a length) is left to the
    interpreted validator, so its own type handling stays the single source of truth.
    """
    low, high = schema.min, schema.max
    if low is None and high is None:
        return []
    if (low is not None and not isinstance(low, int)) or (
        high is not None and not isinstance(high, int)
    ):
        return None
    name = f"_len{tag}"
    lines = [
        "        try:",
        f"            {name} = len(_v)",
        # A len that raises is a failure the interpreted Length reports, not a crash;
        # match its ``except Exception`` so any __len__ blowup defers, never leaks.
        "        except Exception:",
        "            raise _Bail",
    ]
    if low is not None:
        lines += _emit_bound_check(f"{name} < {{bound}}", low, namespace, f"_lmin{tag}")
    if high is not None:
        lines += _emit_bound_check(
            f"{name} > {{bound}}", high, namespace, f"_lmax{tag}"
        )
    return lines


def _inline_match(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline a ``Match`` regular-expression check; ``_v`` is unchanged.

    The compiled pattern is bound live (not re-emitted as source), and ``.match`` is
    used exactly as the interpreted ``Match`` does (anchored at the start). A value the
    pattern does not match, or one ``.match`` cannot take (a non-string ``TypeError``),
    bails to the interpreted ``Match`` for the real ``MatchInvalid``.
    """
    name = f"_re{tag}"
    namespace[name] = schema.pattern
    return [
        "        try:",
        f"            if {name}.match(_v) is None:",
        "                raise _Bail",
        "        except TypeError:",
        "            raise _Bail",
    ]


def _emit_membership(name: str) -> list[str]:
    """Emit a membership bail-check that survives a value ``in`` cannot test.

    A value not in ``name`` bails to the interpreted engine, which reports the real
    "not a valid option" error. ``name`` is either the live ``In`` container or the
    frozenset of an all-literal ``Any``. ``in`` can raise for a value it cannot test:
    ``TypeError`` for an unhashable value against a set, an ``ArithmeticError`` for a
    comparison that overflows, or whatever a value's own ``__eq__`` raises. The
    interpreted ``In`` turns any of those into an ``Invalid``, so the inline form bails
    on all of them and lets the engine report it, rather than leaking the exception.
    """
    # ``_Bail`` is an ``Exception`` too, so the inner one is caught and raised again
    # as itself; testing inline avoids a ``_hit`` store-and-load per check.
    return [
        "        try:",
        f"            if _v not in {name}:",
        "                raise _Bail",
        "        except Exception:",
        "            raise _Bail",
    ]


def _inline_in(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline a plain ``In`` membership test; ``_v`` is unchanged.

    The live ``schema.container`` is bound, not a snapshot, so membership matches the
    interpreted ``In`` exactly: it reflects a later mutation of the container and
    defers to the container's own ``__contains__``. A frozenset stays O(1) and a list
    stays O(n), the same cost the interpreted validator pays, so binding live trades
    no speed against the engine, it only forgoes a compile-time set upgrade the engine
    never did either.
    """
    if schema.fold_case or schema.space is not None:
        return None
    name = f"_in{tag}"
    namespace[name] = schema.container
    return _emit_membership(name)


def _inline_type(schema: type, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline an isinstance check for a plain type; ``_v`` is unchanged.

    ``float`` is the exception: it honors the numeric tower (ADR-017), so an ``int``
    is coerced to ``float`` rather than rejected. A ``float`` subclass or a ``bool``
    bails to the interpreted ``_FloatCheck``, which decides them, so compiled and
    interpreted agree.

    A type that validates itself is not inlined, the same two cases ``_compile_type``
    puts ahead of the bare check: an ``Enum`` (value-or-member coercion) and a type
    with a ``__probatio_validate__`` hook (ADR-007). The hook runs on every value,
    an existing instance included, and may return a different one, so an
    ``isinstance`` test that waves an instance through would skip it. Both stay a
    call to the compiled closure, which runs the real validation.
    """
    if schema is float:
        return [
            "        if type(_v) is float:",
            "            pass",
            "        elif type(_v) is int:",
            "            try:",
            "                _v = float(_v)",
            "            except OverflowError:",
            "                raise _Bail",
            "        else:",
            "            raise _Bail",
        ]
    if issubclass(schema, Enum) or callable(
        getattr(schema, "__probatio_validate__", None)
    ):
        return None
    namespace[f"_ty{tag}"] = schema
    return [f"        if not isinstance(_v, _ty{tag}):", "            raise _Bail"]


def _inline_all(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline an ``All`` chain, bailing the whole chain if a branch is not inlinable.

    The chain tracks when ``_v`` is pinned to a numeric type: after an inlined
    ``Coerce(int)``/``Coerce(float)`` succeeds, a following ``Range``'s type guard
    is provably dead and is elided (``All(Coerce(int), Range(...))`` is the
    dominant hot-path composition). ``Range`` and ``In`` leave ``_v`` unchanged,
    so the knowledge survives them; any other branch conservatively resets it.
    """
    chained: list[str] = []
    numeric = False
    # The branches as ``All`` compiled them, not its live ``validators``.
    for position, sub in enumerate(schema._branch_schemas):  # noqa: SLF001
        sub_tag = f"{tag}_{position}"
        # Ask the same gate ``_inline_validator`` uses, so a subclass that overrides
        # ``__call__`` neither takes the range shortcut nor steers ``numeric``.
        emitter = _emitter_for(sub)
        if numeric and emitter is _inline_range:
            sub_lines = _inline_range(sub, namespace, sub_tag, type_checked=True)
        else:
            sub_lines = _inline_value(sub, namespace, sub_tag)
        if sub_lines is None:
            return None
        chained.extend(sub_lines)
        if emitter is _inline_coerce:
            # The lines were emitted, so ``_inline_coerce`` accepted the target.
            numeric = sub.type is int or sub.type is float
        elif emitter not in (_inline_range, _inline_in):
            numeric = False
    return chained


def _inline_any(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline an ``Any`` (or ``Maybe``) that reduces to a single check; ``_v`` unchanged.

    Three shapes inline. When every branch is a type, ``Any`` exposes ``_types`` as
    ``(type_tuple, allow_none)`` and resolves with one ``isinstance`` (the same fast
    path the engine takes). When every branch is a scalar literal (``Any("a", "b")``,
    the very common enum-like choice), the whole thing is a membership test, so it
    inlines as a frozenset ``in`` exactly like ``In``. Floats are excluded so a ``nan``
    branch (which ``==`` never matches but ``in`` would, by identity) stays interpreted.
    And ``Maybe(X)`` (``Any(X, None)``, one inlinable branch plus ``None``) inlines as a
    ``None`` guard around ``X``.

    A general mixed ``Any`` is *not* inlined as a fall-through cascade: an inline
    branch raises ``_Bail`` both on a real failure and on a deferral (``Coerce(int)``
    bails on a float so the interpreted ``Coerce`` can truncate it). In a cascade a
    deferral-bail would wrongly try the next branch, which might match a value the
    earlier branch only meant to defer (``Any(Coerce(int), float)`` on ``1.5`` would
    return ``1.5`` instead of ``1``). So those stay with the closure, which is correct.
    ``Maybe(X)`` is safe because ``None`` is disjoint from every non-``None`` value: a
    non-``None`` value validates against ``X`` alone, whose bail defers the whole ``Any``.
    """
    types = schema._types  # noqa: SLF001
    if types is not None:
        type_tuple, allow_none = types
        namespace[f"_an{tag}"] = type_tuple
        guard = "_v is not None and " if allow_none else ""
        return [
            f"        if {guard}not isinstance(_v, _an{tag}):",
            "            raise _Bail",
        ]

    # The branches as ``Any`` compiled them, not its live ``validators``.
    branches = schema._branch_schemas  # noqa: SLF001
    if all(
        branch is None or isinstance(branch, (str, bytes, int)) for branch in branches
    ):
        namespace[f"_anin{tag}"] = frozenset(branches)
        return _emit_membership(f"_anin{tag}")

    non_none = [branch for branch in branches if branch is not None]
    if len(non_none) == 1 and len(non_none) < len(branches):
        inner = _inline_value(non_none[0], namespace, tag)
        if inner is not None:
            return ["        if _v is not None:", *["    " + line for line in inner]]
    return None


# The inline emitter for each validator class, bound on first use: a module-level
# import would cycle (``probatio.schema`` imports this module, and the validator
# package imports ``probatio.schema``), and a per-call import was a measurable slice
# of generation cost. Generation first runs long after both modules are initialized,
# so the lazy binding always succeeds.
_EMITTERS: dict[type, _Emitter] | None = None


def _emitters() -> dict[type, _Emitter]:
    """Return the validator class to inline emitter table, imported once."""
    global _EMITTERS  # noqa: PLW0603 - a write-once import cache
    if _EMITTERS is None:
        from probatio.validators.coerce import Coerce  # noqa: PLC0415
        from probatio.validators.combinators import All  # noqa: PLC0415
        from probatio.validators.combinators import Any as AnyValidator  # noqa: PLC0415
        from probatio.validators.comparison import In, Length, Range  # noqa: PLC0415
        from probatio.validators.strings import Match  # noqa: PLC0415
        from probatio.validators.structural import Maybe  # noqa: PLC0415

        _EMITTERS = {
            Maybe: _inline_maybe,
            Coerce: _inline_coerce,
            Range: _inline_range,
            In: _inline_in,
            AnyValidator: _inline_any,
            All: _inline_all,
            Length: _inline_length,
            Match: _inline_match,
        }
    return _EMITTERS


def _emitter_for(schema: Any) -> _Emitter | None:
    """Return the inline emitter for a validator instance, or ``None``.

    The emitter of the nearest class in the MRO wins, but only while the instance
    still runs the ``__call__`` that emitter was written against. A subclass that
    overrides ``__call__`` (a common way to extend a validator) changes what the
    validator does, so inlining its base class would skip the override; it stays a
    closure that calls the real ``__call__``, the same check ``_compile_nested_schema``
    makes for ``Schema`` subclasses.
    """
    emitters = _emitters()
    schema_type = type(schema)
    for cls in schema_type.__mro__:
        # A class with a custom metaclass is never one of the table's own, and its
        # metaclass may make it unhashable or equal to another class, so it is
        # skipped before the lookup (``_compile_type`` guards its lookup the same
        # way). A built-in ancestor further up the MRO is still found.
        if type(cls) is not type:
            continue

        emitter = emitters.get(cls)
        if emitter is not None:
            return emitter if schema_type.__call__ is cls.__call__ else None
    return None


def _inline_twin(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline a call to a nested schema's generated twin, or ``None``.

    A schema that can be generated on the side says so with ``_generated_twin``
    (a nested dataclass schema does): it returns one function that validates and
    builds the value, and passes a bail up to the function calling it, like a
    nested mapping does. Calling the twin here, instead of the schema, keeps
    generated code calling generated code all the way down while the schema itself
    stays interpreted. That split is what bounds a failure: only the outermost
    function reruns its interpreted engine, which calls the nested *schema*, so the
    rerun never re-enters generated code and a failure costs one interpreted run,
    however deep it sits. The hook is read from the type, so an object that
    answers any attribute lookup (a mock) is not mistaken for one.
    """
    make_twin = getattr(type(schema), "_generated_twin", None)
    twin = None if make_twin is None else make_twin(schema)
    if twin is None:
        return None
    namespace[f"_g{tag}"] = twin
    namespace["_Invalid"] = Invalid
    return [
        "        try:",
        f"            _v = _g{tag}(_v)",
        "        except _Invalid:",
        "            raise _Bail",
    ]


def _inline_nested_schema(
    schema: Any, namespace: dict[str, Any], tag: str
) -> list[str] | None:
    """Inline a nested ``Schema`` met outside a mapping value, or ``None``.

    A list element (``[Schema({...})]``) is the usual place. The nested schema's
    interpreted engine is generated along with this function, the way a nested dict
    is, so a failure bails to the outermost function: a mapping engine as a nested
    function, a single-element list inline. Another engine (a multi-element list,
    say) does not generate, so the generated code calls the nested schema's own
    validator, which keeps that call as fast as the nested schema is. A failure
    there reruns that schema's engine and then bails: one rerun for that level,
    never twice the levels below. A subclass with its own ``__call__``, a
    ``Self``-using schema, a schema that opted out with ``compile=False``, and a
    dataclass schema (which answers ``_generated_twin`` for itself) stay a call to
    the instance, through the compiled closure, and so does a schema whose engine
    is neither a mapping nor a sequence.
    """
    schema_cls = _compile._SCHEMA_CLS  # noqa: SLF001
    if (
        not isinstance(schema, schema_cls)
        or type(schema).__call__ is not schema_cls.__call__
        or hasattr(type(schema), "_generated_twin")
        or schema._compile_requested is False  # noqa: SLF001
    ):
        return None
    schema._ensure_built()  # noqa: SLF001
    if schema._uses_self:  # noqa: SLF001
        return None

    # Only a mapping or a sequence engine generates, and only those reject ``None``
    # and every non-container value outright, which ``_inline_maybe`` relies on when
    # it lets ``None`` through untouched. Any other engine (a callable, an
    # ``Object``) stays a call through the compiled closure, behind the guard that
    # normalizes what it raises, as ``_compile_nested_schema`` leaves it.
    engine = schema._nesting_engine()  # noqa: SLF001
    if not isinstance(engine, (_MappingValidator, _SequenceValidator)):
        return None

    if isinstance(engine, _SequenceValidator):
        inline = (
            _inline_sequence(engine._element_schemas, namespace, tag)  # noqa: SLF001
            if engine._base_type is list  # noqa: SLF001
            else None
        )
        if inline is not None:
            return inline
    else:
        generated = _maybe_compile_nested(engine)
        if generated is not engine:
            namespace[f"_g{tag}"] = generated
            return _bailing_call(f"_g{tag}", namespace)

    namespace[f"_s{tag}"] = schema
    return _bailing_call(f"_s{tag}._compiled", namespace)


def _bailing_call(function: str, namespace: dict[str, Any]) -> list[str]:
    """Return lines calling ``function`` on ``_v`` that bail on any failure.

    A nested schema can fail with more than ``Invalid``: a default factory may raise
    ``Invalid`` itself, or a ``ValueError`` that the interpreted path turns into an
    error wherever a callable guard sits around it. Bailing on both lets the
    interpreted engine decide what the failure is, with its full path.
    """
    namespace["_Invalid"] = Invalid
    return [
        "        try:",
        f"            _v = {function}(_v)",
        "        except (_Invalid, ValueError):",
        "            raise _Bail",
    ]


def _nest_inline(
    emit: _Emitter, schema: Any, namespace: dict[str, Any], tag: str, kind: str
) -> list[str] | None:
    """Run an inline emitter one block deeper, splitting into a helper at the limit.

    A list loop and a ``Maybe`` guard each open a block around the lines nested in
    them, and Python refuses a function nested more than 20 blocks deep (``too many
    statically nested blocks``). At the limit the lines go into a helper function of
    their own, where the count starts over. The helper raises ``_Bail`` straight up
    to the outermost function like any inline line, so a failure still costs one
    interpreted run, however deep the schema nests. ``kind`` keeps the helper name
    of a list apart from that of a ``Maybe`` at the same tag.
    """
    depth = _INLINE_DEPTH.get()
    split = depth >= _INLINE_DEPTH_LIMIT
    token = _INLINE_DEPTH.set(0 if split else depth + 1)
    try:
        lines = emit(schema, namespace, tag)
    finally:
        _INLINE_DEPTH.reset(token)

    if lines is None or not split:
        return lines

    # The lines sit at the field-body indent, which is a valid function body too.
    name = f"_n{kind}{tag}"
    source = "\n".join([f"def {name}(_v):", *lines, "        return _v", ""])
    define_function(source, namespace, name)
    return [f"        _v = {name}(_v)"]


def _inline_maybe(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Inline ``Maybe(X)`` where ``X`` is a nested schema; ``None`` passes through.

    This is the shape an optional nested dataclass or TypedDict field
    (``Inner | None``) builds: ``X`` is a dataclass schema with a generated twin, or
    a ``Schema``. A failure inside bails, so the interpreted ``Maybe`` reports it,
    its ``msg`` included. Any other ``Maybe`` stays a call to the validator.

    The schema inlined is the one ``Maybe`` validates through, its ``_schema``,
    fixed when it was built; ``validator`` is a public attribute and can be
    reassigned after the fact without changing what ``Maybe`` runs.
    """
    wrapped = schema._schema.schema  # noqa: SLF001
    inner = _inline_twin(wrapped, namespace, tag)
    if inner is None:
        inner = _nest_inline(_inline_nested_schema, wrapped, namespace, tag, "m")
    if inner is None:
        return None
    return ["        if _v is not None:", *["    " + line for line in inner]]


def _inline_validator(
    schema: Any, namespace: dict[str, Any], tag: str
) -> list[str] | None:
    """Dispatch a non-type value schema to its inline emitter, or ``None``."""
    emitter = _emitter_for(schema)
    return None if emitter is None else emitter(schema, namespace, tag)


def _inline_sequence(
    schema: Sequence[Any], namespace: dict[str, Any], tag: str
) -> list[str] | None:
    """Inline a single-element list schema (``[str]``, ``[All(Coerce(int), ...)]``).

    Each item is validated by the element's own inline lines, with ``_v`` reused as
    the loop variable, and the rebuilt list is left in ``_v``. Only a plain ``list``
    is taken (``type(_v) is list``); a tuple, set, namedtuple, or list subclass bails
    to the interpreted sequence validator, which rebuilds the data's own type and
    reports the full per-item errors. A multi-element list (``[a, b]``, an each-item
    union) or a non-inlinable element also bails. The new list is fresh, so it never
    aliases the input, matching the interpreted validator.
    """
    if len(schema) != 1:
        return None
    element = _nest_inline(_inline_value, schema[0], namespace, f"{tag}s", "l")
    if element is None:
        return None
    src, seq = f"_src{tag}", f"_seq{tag}"
    return [
        "        if type(_v) is not list:",
        "            raise _Bail",
        f"        {src} = _v",
        f"        {seq} = []",
        f"        for _v in {src}:",
        # The element lines sit at the field-body indent; shift them one level deeper
        # to live inside the per-item loop.
        *["    " + line for line in element],
        f"            {seq}.append(_v)",
        f"        _v = {seq}",
    ]


def _inline_value(schema: Any, namespace: dict[str, Any], tag: str) -> list[str] | None:
    """Return inline lines validating ``_v`` against ``schema``, or ``None``.

    The lines leave the validated (and for ``Coerce``, transformed) value in the
    local ``_v`` and raise ``_Bail`` on anything they cannot handle, so the caller
    falls back to the interpreted validator. ``None`` means the schema is not one
    the generator inlines, and the caller calls the compiled closure instead.
    """
    if isinstance(schema, type):
        return _inline_type(schema, namespace, tag)
    if isinstance(schema, list):
        return _inline_sequence(schema, namespace, tag)
    twin = _inline_twin(schema, namespace, tag)
    if twin is not None:
        return twin
    nested = _inline_nested_schema(schema, namespace, tag)
    if nested is not None:
        return nested
    return _inline_validator(schema, namespace, tag)


def _maybe_compile_nested(check_value: Any) -> Any:
    """Compile a nested mapping value, so the inner mapping runs generated too.

    A nested dict value (``"data": {...}``) is validated by a ``_MappingValidator``
    closure; generating it turns that inner per-key loop into straight-line code as
    well, which is most of why a flat schema compiles well but a nested one barely
    did. The compiled inner passes a bail up instead of handling it, so a failure deep
    in the tree runs the interpreted engine once, from the outermost mapping, which
    produces the right errors, paths, and order. A nested ``Schema`` value compiles
    to its engine (see ``_compile_nested_schema``), so it is generated here the same
    way. Anything that does not generate (a recursive ``$ref``, an unsupported
    shape) keeps its interpreted validator unchanged.

    The result is kept on the engine. A schema shared by many others (a common
    sub-schema of a large config) is then generated once, not once per schema that
    holds it.
    """
    if not isinstance(check_value, _MappingValidator):
        return check_value

    generated = check_value.__dict__.get("_nested_generated", _MISSING)
    if generated is _MISSING:
        generated = compile_mapping(check_value, nested=True)
        check_value.__dict__["_nested_generated"] = generated
    return generated if generated is not None else check_value


def _key_source(index: int, key: str, namespace: dict[str, Any]) -> str:
    """Return the source that spells ``key`` in generated code.

    An exact ``str`` is emitted as its ``repr``, a constant. Any other string key (a
    ``StrEnum`` member) has a ``repr`` that is not source, so the key itself is bound
    into the namespace and the generated code names it. A key stored on a miss (a
    default) is then the schema's own member, as the engine stores it, and a key the
    input supplies keeps the input's object, because writing to a dict key that is
    already there leaves the key alone.
    """
    if type(key) is str:
        return repr(key)

    name = f"_key{index}"
    namespace[name] = key
    return name


def _emit_store(
    index: int, candidate: _Candidate, namespace: dict[str, Any], target: str | None
) -> list[str]:
    """Emit the lines validating ``_v`` for one key and storing it into ``target``.

    With ``target`` as ``None`` the value is validated and nothing is stored, which
    is what a ``Remove`` key needs before it is dropped.
    """
    value_type = candidate.value_type
    if value_type is not None:
        namespace[f"_t{index}"] = value_type
        if target is None:
            return [
                f"        if not isinstance(_v, _t{index}):",
                "            raise _Bail",
            ]
        return [
            f"        if isinstance(_v, _t{index}):",
            f"            {target} = _v",
            "        else:",
            "            raise _Bail",
        ]

    # A mapping engine (an inline dict, or a nested ``Schema`` holding one) is
    # generated along with this function, so a failure in it bails to the outermost.
    inline = (
        None
        if isinstance(candidate.check_value, _MappingValidator)
        else _inline_value(candidate.value_schema, namespace, str(index))
    )
    if inline is not None:
        return inline if target is None else [*inline, f"        {target} = _v"]

    namespace[f"_c{index}"] = _maybe_compile_nested(candidate.check_value)
    call = f"_c{index}(_v)" if target is None else f"{target} = _c{index}(_v)"
    return [
        "        try:",
        f"            {call}",
        "        except _Invalid:",
        "            raise _Bail",
    ]


def _emit_remove(
    index: int,
    candidate: _Candidate,
    namespace: dict[str, Any],
    key: str,
    *,
    seeded: bool,
) -> list[str]:
    """Emit the fast-path lines for a literal ``Remove`` key.

    The engine validates a ``Remove`` value and drops the key when it passes. One
    that fails is not consumed: it falls to the extra-key policy, which keeps it,
    drops it, or reports it. That is three outcomes to reproduce for a value that
    is wrong anyway, so a failing value bails and the engine settles it. An absent
    key needs nothing. ``seeded`` says ``out`` was copied from the input, so the
    key is in it and has to go.
    """
    body = _emit_store(index, candidate, namespace, None)
    if seeded:
        body.append(f"        del out[{key}]")

    # A value nothing checks (``Length()``, an empty ``All``) under
    # ``REMOVE_EXTRA``, where ``out`` never held the key: nothing to do.
    if not body:
        return []

    return [
        f"    _v = data.get({key}, _MISSING)",
        "    if _v is not _MISSING:",
        *body,
    ]


def _emit_field(  # noqa: PLR0913
    index: int,
    candidate: _Candidate,
    namespace: dict[str, Any],
    key: str,
    target: str,
    *,
    constructing: bool,
) -> list[str]:
    """Emit the fast-path lines for one literal key, storing into ``target``.

    ``key`` is the source spelling of the key (see ``_key_source``). ``target`` is
    the left-hand side the validated value is assigned to: ``out[k]`` for a plain
    mapping, or a local ``_a{i}`` when the result is splatted straight into a
    dataclass constructor (so no intermediate dict is built). When
    ``constructing``, every local must end up assigned, so a key left without a
    value bails instead of being skipped.
    """
    store = _emit_store(index, candidate, namespace, target)

    # A missing key that ends up with no value: a required one is the failure
    # path, and so is a field the dataclass constructor needs a value for. An
    # optional mapping key is simply not stored, as the interpreted engine does.
    unfilled = "raise _Bail" if candidate.required or constructing else "pass"

    marker = candidate.default_marker
    if marker is None or (
        # A required key with no default at this moment, on a marker that stores
        # its default (no property to compute one): missing is the failure path.
        # Should the marker be given a default later, the bail hands the call to
        # the interpreted engine, which reads it. That keeps the default block
        # out of the generated code for every plain required key.
        candidate.required
        and stores_its_default(marker)
        and isinstance(marker.default, Undefined)
    ):
        absent = [f"        {unfilled}"]
    else:
        # The marker's default is read only here, when the key is missing, the
        # way the interpreted engine reads it. The two odd outcomes, a default
        # that is ``UNDEFINED`` right now and a factory that declines, bail: the
        # interpreted engine knows what each means for this key, and spelling
        # that out per key would grow the generated source for cases that are
        # rare.
        namespace[f"_m{index}"] = marker
        absent = [
            f"        _f = _m{index}.default",
            "        if isinstance(_f, _UNDEFINED_CLS):",
            "            raise _Bail",
            "        _v = _f()",
            "        if isinstance(_v, _UNDEFINED_CLS):",
            "            raise _Bail",
            *store,
        ]

    if candidate.required:
        # A required key fetches by subscript: one specialized ``BINARY_SUBSCR``
        # instead of a bound ``dict.get`` call plus a sentinel test per field. The
        # ``KeyError`` fires only when the key is missing, which is either the
        # failure path (it bails to the interpreted engine) or a default.
        return [
            "    try:",
            f"        _v = data[{key}]",
            "    except KeyError:",
            *absent,
            "    else:",
            *store,
        ]

    return [
        f"    _v = data.get({key}, _MISSING)",
        "    if _v is _MISSING:",
        *absent,
        "    else:",
        *store,
    ]


def _emit_seed(extra: int, kept: frozenset[Any], namespace: dict[str, Any]) -> str:
    """Emit the expression seeding ``out``, so its key order is the input's.

    The engine writes keys in the order the *input* has them and appends a defaulted
    key after all of those, while the generated field lines run in schema declaration
    order. Seeding ``out`` from the input closes that gap: overwriting a key leaves
    its position alone, so every present key keeps the slot the input gave it, and a
    defaulted key (absent from the input, so never seeded) lands after them all. What
    the seed puts in a slot to begin with is per-policy; either way the field lines
    below overwrite every key the schema knows about with its validated value.
    """
    if extra == REMOVE_EXTRA:
        # Unknown keys are dropped, so they are never seeded in the first place, and
        # the input's values are not worth copying: a seeded key is by construction a
        # schema key that is present, so the field lines below always overwrite it (or
        # bail, and then this dict is thrown away). Placeholders reserve the slot for
        # a third of what carrying the real value over costs. ``kept`` leaves out
        # the ``Remove`` keys, which are dropped as well.
        namespace["_allowed"] = kept
        return "{_k: None for _k in data if _k in _allowed}"

    # ALLOW_EXTRA keeps an unknown key with its input value, which is exactly what
    # the seed leaves behind untouched. PREVENT_EXTRA bails on one (below), so there
    # every seeded key is a schema key that the field lines overwrite, or a
    # ``Remove`` key that its own lines delete again.
    # The seed reads them up front, where the engine reads each as it walks the input.
    # Only a validator that rewrites its own input can tell, which is undefined here.
    return "dict(data)"


def _emit_extra(
    extra: int, allowed: frozenset[Any], namespace: dict[str, Any]
) -> list[str]:
    """Emit the extra-key check for the given policy, binding what it needs.

    Only PREVENT_EXTRA needs a check of its own; the other two policies are already
    served by how ``_emit_seed`` builds ``out``.
    """
    if extra == PREVENT_EXTRA:
        # The keys view superset-checks against the allowed set in C; the prebound
        # method skips a rich-comparison dispatch per call. An unexpected key bails
        # so the interpreted path reports it (with its suggestion).
        namespace["_issuperset"] = allowed.issuperset
        return ["    if not _issuperset(data.keys()):", "        raise _Bail"]
    return []


def _emit_groups(validator: _MappingValidator, keys: list[str]) -> list[str]:
    """Emit a bail for every ``Exclusive`` and ``Inclusive`` group that does not hold.

    The engine checks the groups after every key, counting the members the input
    holds. A group that does not hold is an error, so it bails, and the engine
    reports it in its own place among the other errors. A group that holds needs
    nothing more: the generator takes no group with a default (``_is_generatable``),
    so the only thing an empty group can do is fail a ``required`` group.
    """
    candidates = validator._candidates  # noqa: SLF001
    lines: list[str] = []

    for _, members in validator._exclusive_groups:  # noqa: SLF001
        present = " + ".join(f"({keys[index]} in data)" for index in members)
        # At most one member, or exactly one when the group is required.
        if any(candidates[index].exclusive_required for index in members):
            lines += [f"    if {present} != 1:", "        raise _Bail"]
        else:
            lines += [f"    if {present} > 1:", "        raise _Bail"]

    for _, members in validator._inclusive_groups:  # noqa: SLF001
        # All members or none.
        present = " + ".join(f"({keys[index]} in data)" for index in members)
        lines += [f"    if 0 < {present} < {len(members)}:", "        raise _Bail"]

    return lines


def compile_mapping(
    validator: _MappingValidator,
    *,
    construct: type | None = None,
    fallback: Callable[[Any], Any] | None = None,
    nested: bool = False,
) -> Callable[[Any], Any] | None:
    """Generate a fast success-path validator for ``validator``, or ``None``.

    Returns ``None`` (the schema stays interpreted) unless the mapping is the
    simple shape the generator handles. With ``construct`` set (a dataclass type), each
    field is validated into a local and splatted straight into the constructor
    (``Type(name=_a0, age=_a1, ...)``), with no intermediate dict, fusing the
    mapping validation and the object construction; ``fallback`` is then the
    interpreted validator that does both, used on any bail. Construction needs every
    field present (each dataclass field is required or carries its default, so the
    locals are always assigned), so an ``ALLOW_EXTRA`` mapping (which keeps unknown
    keys the constructor would reject) is not generated.

    ``nested`` marks a mapping generated as a value inside another generated mapping,
    or a dataclass twin, which is the only caller of the result. On a bail, or on
    data it leaves to the engine (anything but a dict or a plain dict subclass), it
    raises ``_Bail`` instead of running its own interpreted validator. A twin is the
    exception for data that is not a dict: that is usually an instance of the
    dataclass, which ``fallback`` passes straight through, so it still goes there
    rather than taking the whole tree off the generated path. When the data is
    invalid, the enclosing function bails as well and re-validates this subtree
    anyway, so an interpreted run here would be thrown away, once per level of
    nesting: a failure cost that grows with the square of the depth. The price is paid by a value the
    generated code only defers on (a float for ``Coerce(int)``, say): the engine
    accepts it, but the whole tree now takes the interpreted run, not just this
    mapping, which also calls the validators of the enclosing mappings a second
    time.
    """
    constructing = construct is not None
    if not _is_generatable(validator, constructing=constructing):
        return None

    # One of the three constants: ``_is_generatable`` turned a callable away.
    extra = cast("int", validator._extra)  # noqa: SLF001
    if constructing and extra == ALLOW_EXTRA:
        return None

    candidates = validator._candidates  # noqa: SLF001
    namespace: dict[str, Any] = {
        "_MISSING": _MISSING,
        "_Bail": _Bail,
        "_Invalid": Invalid,
        "_UNDEFINED_CLS": Undefined,
        "_interpreted": validator if fallback is None else fallback,
        "_Type": construct,
    }
    keys = [
        _key_source(index, candidate.key_schema, namespace)
        for index, candidate in enumerate(candidates)
    ]
    allowed = frozenset(candidate.key_schema for candidate in candidates)
    kept = frozenset(
        candidate.key_schema for candidate in candidates if not candidate.remove
    )
    if not constructing:
        # An exact dict, the case nearly every call is, passes with one identity
        # test and gets the seed as a plain dict. A dict subclass (a YAML loader
        # hands one out for every mapping) takes the generated path too, if it
        # overrides nothing either side observes: ``out`` is then that subclass,
        # built empty before validation the way the engine builds it, and filled
        # through the same inherited dict methods. Anything else defers to the
        # engine: a subclass that overrides one (its constructor included), a
        # foreign Mapping or a wrong type (the engine accepts the Mapping superset
        # and raises the right type error). A nested mapping leaves that to the
        # enclosing function, like any bail.
        defer = "raise _Bail" if nested else "return _interpreted(data)"
        namespace["_plain_ids"] = _PLAIN_DICT_SUBCLASS_IDS
        namespace["_is_plain_dict_subclass"] = _is_plain_dict_subclass
        namespace["_dict_update"] = dict.update
        seed = _emit_seed(extra, kept, namespace)
        # The subclass inherits ``dict.update``, which fills it the way the seed
        # fills a dict. The ``dict(data)`` seed is a copy of the input, which the
        # update makes itself, so there the input goes in directly.
        subclass_seed = "data" if seed == "dict(data)" else seed
        # The set answers for a class judged plain before, without a call.
        unjudged = "id(_cls) not in _plain_ids"
        prologue = [
            "    if type(data) is not dict:",
            "        _cls = type(data)",
            f"        if {unjudged} and not _is_plain_dict_subclass(_cls):",
            f"            {defer}",
            "        out = _cls()",
            f"        _dict_update(out, {subclass_seed})",
            "    else:",
            f"        out = {seed}",
        ]
    else:
        # The fused constructor path builds no out dict. It reads the fields by key,
        # where the engine reads ``items()``, so it takes an exact dict, and a dict
        # subclass only if it overrides nothing either side observes, the same gate
        # as above. Anything else goes to the fused engine: a foreign type, a dict
        # subclass that overrides one, and an existing instance of the dataclass
        # (one that is also a dict included), which the engine passes through as is.
        namespace["_plain_ids"] = _PLAIN_DICT_SUBCLASS_IDS
        namespace["_is_plain_dict_subclass"] = _is_plain_dict_subclass
        prologue = [
            "    if type(data) is not dict:",
            "        _cls = type(data)",
            "        if (",
            "            not isinstance(data, dict)",
            "            or isinstance(data, _Type)",
            "            or (id(_cls) not in _plain_ids",
            "                and not _is_plain_dict_subclass(_cls))",
            "        ):",
            "            return _interpreted(data)",
        ]

    # The field and extra-key lines are emitted at the function-body indent; they go
    # inside the ``try`` here, so they are shifted one level deeper.
    body: list[str] = []
    kwargs: list[str] = []
    for index, (candidate, key) in enumerate(zip(candidates, keys, strict=True)):
        if candidate.remove:
            field_lines = _emit_remove(
                index,
                candidate,
                namespace,
                key,
                seeded=extra != REMOVE_EXTRA,
            )
        else:
            if constructing:
                target = f"_a{index}"
                kwargs.append(f"{candidate.key_schema}=_a{index}")
            else:
                target = f"out[{key}]"
            field_lines = _emit_field(
                index, candidate, namespace, key, target, constructing=constructing
            )
        body += ["    " + line for line in field_lines]
    body += ["    " + line for line in _emit_groups(validator, keys)]
    body += ["    " + line for line in _emit_extra(extra, allowed, namespace)]

    if not body:
        # A zero-field mapping with REMOVE_EXTRA emits nothing into the ``try``
        # (no fields, no extra-key copy), which would be a syntax error; a bare
        # ``pass`` keeps the block valid and still bails on a non-dict.
        body.append("        pass")

    if construct:
        # Construction runs outside the field try. A dataclass constructor (its
        # ``__post_init__``) can raise ``ValueError`` or ``Invalid`` on a value the
        # field checks let through; the interpreted constructor turns those into a
        # ``ValueInvalid`` / ``MultipleInvalid``. Defer to it so the compiled path
        # reports the identical error instead of leaking the raw exception. Any other
        # exception (a genuine constructor ``TypeError``) propagates in both paths.
        tail = [
            "        try:",
            f"            return _Type({', '.join(kwargs)})",
            "        except (ValueError, _Invalid):",
            "            pass",
        ]
    else:
        tail = ["        return out"]
    lines = [
        "def _validate(data):",
        *prologue,
        "    try:",
        *body,
        "    except _Bail:",
        "        raise" if nested else "        pass",
        "    else:",
        *tail,
        *_fallback_lines(nested=nested, constructing=constructing),
    ]

    return define_function("\n".join(lines), namespace, "_validate")


def _fallback_lines(*, nested: bool, constructing: bool) -> list[str]:
    """Return the lines a generated mapping runs once its fast path has given up.

    They run after the ``try``, never inside an ``except``: an error the
    interpreted engine raises there would carry the internal ``_Bail``, or the
    constructor's exception, as its ``__context__``. That shows in every traceback,
    and keeps the input alive for as long as the error is. A nested function leaves
    the fallback to its caller. A nested mapping never gets here (its ``try``
    returns or raises), but a twin whose constructor refused the values does, and
    bails like any other failure.
    """
    if not nested:
        return ["    return _interpreted(data)"]

    return ["    raise _Bail"] if constructing else []


def compile_sequence(validator: _SequenceValidator) -> Callable[[Any], Any] | None:
    """Generate a fast success-path validator for a single-element list schema.

    A top-level ``Schema([element])`` is a sequence of one element schema, validated
    interpreted by ``_SequenceValidator`` as a chain of validator calls per item.
    This unrolls it into a generated loop with the element inlined, the same
    ``_inline_sequence`` a list-valued mapping field already uses, so each item costs
    straight-line code rather than a stack of calls. Returns ``None`` (the schema
    stays interpreted) unless ``validator`` was built from a single-element list
    whose element inlines. ``validator`` is also the fallback, used on any bail and
    for a non-list input (a tuple, a list subclass), which it rebuilds as its own
    type.

    The element is read from the declaration ``validator`` was built from, not from
    the schema's ``schema`` attribute: a caller may have mutated or replaced that
    since, and the engine this falls back to never saw the change.
    """
    namespace: dict[str, Any] = {"_Bail": _Bail, "_interpreted": validator}
    inline = (
        _inline_sequence(validator._element_schemas, namespace, "0")  # noqa: SLF001
        if validator._base_type is list  # noqa: SLF001
        else None
    )
    if inline is None:
        return None

    # ``_inline_sequence`` already guards ``type(_v) is not list`` and leaves the
    # rebuilt list in ``_v``; here ``_v`` starts as the incoming data.
    lines = [
        "def _validate(data):",
        "    _v = data",
        "    try:",
        *inline,
        "    except _Bail:",
        "        pass",
        "    else:",
        "        return _v",
        # After the ``try``, so its errors do not carry ``_Bail`` as context.
        "    return _interpreted(data)",
    ]
    return define_function("\n".join(lines), namespace, "_validate")
