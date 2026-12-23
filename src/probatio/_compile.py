"""The schema compile walk: turn a declarative schema into a validating callable.

This is the construction hot path, split out of ``schema.py`` as free functions so
it can be optimized as its own unit without touching ``Schema`` itself, which must
stay a plain Python class because user code and the dataclass/TypedDict builders
subclass it. (A mypyc build of the package was explored and never adopted:
probatio stays pure Python, ADR-005.) ``Schema.__init__`` threads its
``extra``/``required`` into a small :class:`CompileCtx` and calls
:func:`compile_node`; the ``Self`` recursion and the leaf-validator factories live
here too, since the walk produces them.

``Schema`` is referenced only for one ``isinstance`` check (a nested ``Schema`` reused
as a value); it is registered by ``schema.py`` at import through
:data:`_SCHEMA_CLS`, so this module never imports ``schema`` and the two stay free of
an import cycle.
"""

from __future__ import annotations

import os
import sys
import warnings
import weakref
from contextvars import ContextVar
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, get_args, get_origin

from probatio._engine import (
    PREVENT_EXTRA,
    CompiledSchema,
    DefaultMarker,
    _Candidate,
    _MappingValidator,
    _ObjectValidator,
    _SequenceValidator,
    same_extra_policy,
    stores_its_default,
)
from probatio._protocols import child_schemas
from probatio.error import (
    EnumInvalid,
    Invalid,
    MultipleInvalid,
    ScalarInvalid,
    SchemaError,
    TypeInvalid,
    ValueInvalid,
)
from probatio.markers import (
    Alias,
    Exclusive,
    Extra,
    Forbidden,
    Inclusive,
    Marker,
    Object,
    Optional,
    Remove,
    Required,
    Secret,
    Self,
    Undefined,
    resolve_key,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from probatio._engine import ExtraPolicy
    from probatio._protocols import NeedsExtraHook, SelfValidateHook, WithExtraHook

# The ``Schema`` class, registered by ``schema.py`` at import time (before any
# compile runs). Held as a plain reference so this module needs no import of
# ``schema``, breaking what would otherwise be an import cycle. ``compile_node`` reads
# it to recognize a nested ``Schema`` reused as a mapping value, and the code
# generator to follow one when it looks for a recursive ``$ref``.
_SCHEMA_CLS: Any = None


# The schema currently being compiled, so a ``Self`` reference inside it can be
# resolved to the enclosing (root) schema. Only the outermost compile sets it.
_COMPILING_ROOT: ContextVar[Any] = ContextVar(
    "probatio_compiling_root",
    default=None,
)

# True while ``compile_schema`` compiles a combinator's sub-schema. A ``Self``
# there is wrapped in its own ``Schema(Self)`` (so it has no enclosing mapping at
# compile time), and is resolved at validation time instead of being rejected the
# way a bare ``Schema(Self)`` is.
_COMPILING_FOR_COMBINATOR: ContextVar[bool] = ContextVar(
    "probatio_compiling_for_combinator",
    default=False,
)

# The schema currently being validated, so a ``Self`` deferred from inside a
# combinator resolves to the enclosing schema at call time (when its compile-time
# root was only the throwaway ``Schema(Self)`` wrapper).
_ACTIVE_ROOT: ContextVar[Any] = ContextVar(
    "probatio_active_root",
    default=None,
)

# Current ``Self`` recursion depth, so cyclic or pathologically deep data raises a
# clean Invalid instead of crashing the interpreter with a RecursionError. Each
# ``Self`` level costs several stack frames, so the cap is a fraction of the
# interpreter's recursion limit, read live so a caller that raises the limit for
# genuinely deep data scales with it.
_SELF_DEPTH: ContextVar[int] = ContextVar("probatio_self_depth", default=0)
_SELF_DEPTH_DIVISOR = 8


class _RecursionTooDeepError(RecursionError):
    """The depth budget ran out below the outermost guarded level.

    A ``RecursionError`` and not an ``Invalid``, so nothing on the way out takes
    it for a value that did not match; see ``recursion_guard``.
    """


class recursion_guard:  # noqa: N801 - a context manager, named like contextlib's
    """Bound recursive validation so deep or cyclic data fails cleanly.

    Raises ``Invalid`` once the recursion passes a fraction of the interpreter's
    limit, rather than letting Python crash with ``RecursionError``. Used by
    ``Self``, the JSON Schema decoder's recursive ``$ref`` validators, and the
    recursive-dataclass reference.

    ``cost`` is how much one level counts against the shared budget. It defaults to
    1 (``Self`` and ``$ref``, a couple of stack frames per level); a heavier path
    passes a larger cost so the guard fires before the real stack overflows. The
    budget is shared, so mixed recursion (a ``Self`` schema containing a recursive
    dataclass, say) accounts for both correctly.

    The ``Invalid`` is raised by the outermost guarded level only. The level
    that runs out of budget raises a ``RecursionError`` of its own, which
    travels up to there untouched. Raised as an ``Invalid`` where the budget
    ran out, an ``Any`` on the way up would take it for a branch that did not
    match and walk the data again for its next branch, at every level:
    ``Any(Self, Self)`` then doubles its work with each level of the data.

    The count is an estimate: how many frames a level takes depends on what the
    schema wraps the recursion in (``All(Any(All(...)))`` costs more than a bare
    ``Self``), and on how deep the caller already is. A ``RecursionError`` from
    the interpreter itself takes the same way out.

    A plain class rather than ``@contextmanager``: it sits on the per-level
    recursion hot path, and skipping the generator machinery is roughly twice as
    fast per ``with``.
    """

    __slots__ = ("_cost", "_outermost", "_token")

    def __init__(self, cost: int = 1) -> None:
        """Store how much this level costs against the shared depth budget."""
        self._cost = cost

    def __enter__(self) -> None:
        """Charge one level; past the budget, raise for the outermost one to report."""
        depth = _SELF_DEPTH.get() + self._cost
        outermost = depth == self._cost
        if depth > sys.getrecursionlimit() // _SELF_DEPTH_DIVISOR:
            # A single level over budget has no level above it to report.
            if outermost:
                raise Invalid(translation_key="recursion_too_deep")

            raise _RecursionTooDeepError

        self._outermost = outermost
        self._token = _SELF_DEPTH.set(depth)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: object,
    ) -> None:
        """Release this level's charge, and report a stack overflow as too deep."""
        _SELF_DEPTH.reset(self._token)

        if self._outermost and isinstance(error, RecursionError):
            raise Invalid(translation_key="recursion_too_deep") from error


def _deferred_self(data: Any) -> Any:
    """Validate ``data`` against the schema being validated (a deferred ``Self``).

    Used when ``Self`` was compiled inside a combinator, so its enclosing schema
    was not known at compile time. The active root is set by ``Schema.__call__``,
    so a ``Self`` reached only by calling a combinator on its own (never through a
    schema) is a definition error rather than a crash.
    """
    root = _ACTIVE_ROOT.get()
    if root is None:
        message = "Self has no enclosing schema to validate against"
        raise SchemaError(message)

    with recursion_guard():
        return root._compiled(data)  # noqa: SLF001


def _schema_uses_self(node: Any) -> bool:
    """Report whether ``Self`` appears anywhere in a schema definition.

    Only such schemas record an active root when validated (the contextvar is not
    free), so every non-recursive schema skips that cost. The walk descends into
    mappings, sequences, and the raw children of combinators and wrappers (see
    ``child_schemas``); it does not enter a nested ``Schema``, which resolves its
    own ``Self``.
    """
    if node is Self:
        return True
    if isinstance(node, dict):
        return any(
            _schema_uses_self(k) or _schema_uses_self(v) for k, v in node.items()
        )
    if isinstance(node, list | tuple | set | frozenset):
        return any(_schema_uses_self(element) for element in node)
    return any(_schema_uses_self(child) for child in child_schemas(node))


def _match_any_key(key: Any) -> Any:
    """Return the key unchanged: an ``Extra`` catch-all matches any key."""
    return key


class _TypeCheck:
    """A compiled ``isinstance`` check the engine can inline via ``checked_type``.

    Behaves like the closure ``_compile_type`` used to return when called, but
    exposes the type so the mapping and sequence loops can do the isinstance
    inline and avoid a call per value on the hot path.
    """

    __slots__ = ("_expected", "checked_type")

    def __init__(self, checked_type: type) -> None:
        """Store the type to check and its name for the error message."""
        self.checked_type = checked_type
        self._expected = checked_type.__name__

    def __call__(self, data: Any) -> Any:
        """Require the value to be an instance of the expected type."""
        if not isinstance(data, self.checked_type):
            # Built inline, not through ``_engine._type_error``: a miss here is also
            # how a mixed ``Any`` moves on to its next branch on a valid input, and
            # the extra call measured about 5% on that path.
            raise TypeInvalid(
                context={"expected": self._expected},
                translation_key="expected_type",
                placeholders={"expected": self._expected},
            )
        return data


class _FloatCheck:
    """Validate ``float`` honoring the PEP 484 numeric tower: an ``int`` is accepted.

    A bare ``float`` accepts a ``float`` unchanged and an ``int`` normalized to
    ``float``, and rejects everything else (a ``str``, ``None``, and ``bool``, which
    is an ``int`` subclass but not a number a ``float`` field should hold). This is a
    deliberate deviation from voluptuous, whose ``isinstance`` rejects an ``int``
    here (ADR-017): ``5`` genuinely is a valid ``float`` value, and probatio's own
    ``to_json_schema`` already emits ``{"type": "number"}``, which accepts integers.

    It accepts *and coerces* rather than passing the ``int`` through, so a ``float``
    field never ends up holding an ``int`` and the "the type is true" invariant
    holds. Unlike ``_TypeCheck`` it exposes no ``checked_type``, so the mapping and
    sequence engines never inline it as a bare ``isinstance`` (which cannot coerce)
    and always call it, keeping the normalized value.
    """

    __slots__ = ()

    # Read by the ``Any``/``Union`` fast path to recognize the float tower without a
    # circular import: its accept set is a ``float`` or an ``int`` (never a ``bool``).
    is_float_tower = True

    def __call__(self, data: Any) -> Any:
        """Return a ``float`` unchanged, an ``int`` as ``float``, else raise."""
        if isinstance(data, float):
            return data
        if isinstance(data, int) and not isinstance(data, bool):
            try:
                return float(data)
            except OverflowError:
                # An integer too large to represent as a float (``10**400``, which
                # JSON can decode from untrusted input) is rejected cleanly rather
                # than leaking the ``OverflowError`` a leaf validator must never
                # raise, like ``Coerce`` guards the same conversion.
                pass
        raise TypeInvalid(
            context={"expected": "float"},
            translation_key="expected_type",
            placeholders={"expected": "float"},
        )


# One shared, immutable ``_FloatCheck``: like the ``_TypeCheck`` instances below it
# carries no per-schema state, so every ``float`` schema holds the same one.
_FLOAT_CHECK = _FloatCheck()


# One shared ``_TypeCheck`` per builtin type: these are by far the most common
# type schemas, they cannot grow a ``__probatio_validate__`` (builtins reject
# setattr), and a ``_TypeCheck`` is immutable (slots, never written after init),
# so every schema can hold the same instance instead of allocating its own.
# ``float`` is intentionally absent: it maps to ``_FLOAT_CHECK`` (the numeric
# tower, ADR-017), not a bare ``isinstance``.
_BUILTIN_TYPE_CHECKS: dict[type, _TypeCheck] = {
    builtin: _TypeCheck(builtin)
    for builtin in (
        str,
        int,
        bool,
        bytes,
        bytearray,
        complex,
        list,
        tuple,
        dict,
        set,
        frozenset,
    )
}


class _EnumCheck:
    """Validate against an ``Enum``, accepting a member or one of its values.

    A bare ``Enum`` used as a schema would otherwise validate by ``isinstance``,
    which rejects the member's value, the string a loader hands you, and accepts
    only an already-built member. This accepts a member instance unchanged, or any
    value that maps to one (returning the member), and reports the valid values
    otherwise. It is the built-in consumer of the self-validation idea for the
    stdlib types that cannot carry the protocol method (ADR-007); ``Flag`` and the
    ``IntEnum``/``StrEnum`` family ride here too, since they all subclass ``Enum``.
    """

    __slots__ = ("_enum", "_expected")

    def __init__(self, enum_cls: type[Enum]) -> None:
        """Store the enum type and its name for the error message."""
        self._enum = enum_cls
        self._expected = enum_cls.__name__

    def __call__(self, data: Any) -> Any:
        """Return the matching member, or raise ``EnumInvalid`` listing the values."""
        if isinstance(data, self._enum):
            return data
        try:
            return self._enum(data)
        except (ValueError, TypeError) as exc:
            # ValueError: no member has this value. TypeError: the value is
            # unhashable, so the value-to-member lookup cannot even be tried.
            values = [member.value for member in self._enum]
            raise EnumInvalid(
                context={"expected": self._expected, "values": values},
                translation_key="value_one_of",
                placeholders={"values": values},
            ) from exc


class CompileCtx:
    """The per-build state the compile walk threads instead of a ``Schema``.

    ``extra`` and ``required`` are the enclosing schema's policies, read while
    compiling its keys. ``uses_self`` starts false and is set true the moment a
    ``Self`` (or a combinator branch holding one) is reached, so the walk runs once
    and ``Schema`` reads the result back afterwards.
    """

    __slots__ = ("extra", "required", "uses_self")

    def __init__(self, extra: ExtraPolicy, required: bool) -> None:  # noqa: FBT001
        """Start a build with the schema's extra-key and required policies."""
        self.extra = extra
        self.required = required
        self.uses_self = False


def compile_node(schema: Any, ctx: CompileCtx) -> CompiledSchema:  # noqa: PLR0911, PLR0912
    """Dispatch a schema node to the right compiler for its kind."""
    if schema is Self:
        ctx.uses_self = True
        return _compile_self()
    if isinstance(schema, type):
        return _compile_type(schema)
    # Object subclasses dict, so it has to be matched before the dict branch.
    if isinstance(schema, Object):
        if type(schema) is not Object:
            _warn_voluptuous_hook(type(schema))
        return _compile_object(schema, ctx)
    if isinstance(schema, dict):
        # A plain dict, list, tuple or set carries no hook, so only a subclass
        # of one is asked: the common node pays nothing for the check.
        if type(schema) is not dict:
            _warn_voluptuous_hook(type(schema))
        return _compile_dict(schema, ctx)
    if isinstance(schema, list | tuple | set | frozenset):
        if _is_sequence_subclass(type(schema)):
            _warn_voluptuous_hook(type(schema))
        return _compile_sequence(schema, ctx)
    if (
        _SCHEMA_CLS is not None
        and isinstance(schema, _SCHEMA_CLS)
        and (direct := _compile_nested_schema(schema)) is not None
    ):
        return direct
    if is_parameterized_container(schema):
        return compile_node(container_from_annotation(schema, ctx.extra), ctx)
    if callable(schema):
        # A combinator compiles its branches at construction with the strict
        # default extra. When this schema sets a different policy, rebind the
        # combinator so the policy reaches dict schemas nested inside it
        # (matching voluptuous), on a copy so the shared instance is untouched.
        if not same_extra_policy(ctx.extra, PREVENT_EXTRA):
            rebind: WithExtraHook | None = getattr(
                schema, "__probatio_with_extra__", None
            )
            # Rebinding only matters when a branch holds a nested mapping (the
            # policy changes how a dict compiles); a combinator of types and
            # lists compiles identically, so skip the copy and recompile.
            needs: NeedsExtraHook | None = getattr(
                schema, "__probatio_needs_extra__", None
            )
            if rebind is not None and (needs is None or needs()):
                schema = rebind(ctx.extra)

        # A combinator or wrapper compiled its own branches at construction, so
        # the compile walk never descends into them; detect a ``Self`` nested in
        # one on the branch node itself. Only a node that holds child schemas
        # (``validators``/``validator``) can carry a nested ``Self``, so a plain
        # leaf validator skips the walk entirely. The test sniffs those two
        # attributes rather than asking ``child_schemas``: a third-party node
        # with the hook but neither attribute is never walked, and a property
        # behind either attribute runs here. Asking the hook instead would
        # change both.
        if not ctx.uses_self and (
            hasattr(schema, "validators") or hasattr(schema, "validator")
        ):
            ctx.uses_self = _schema_uses_self(schema)

        _warn_voluptuous_hook(type(schema))

        # probatio's own validators always raise Invalid (never leak a
        # ValueError), so they can be called directly. Arbitrary callables go
        # through the guard that turns a ValueError into an Invalid.
        return (
            cast("CompiledSchema", schema)
            if getattr(schema, "__probatio_safe__", False)
            else _compile_callable(schema)
        )

    _warn_voluptuous_hook(type(schema))
    return _compile_literal(schema)


# The built-in containers whose parameterized form (``list[int]``,
# ``dict[str, str]``, ``typing.List[int]``) validates its type arguments.
_PARAMETERIZED_CONTAINERS = frozenset({list, set, frozenset, dict, tuple})


def is_parameterized_container(schema: Any) -> bool:
    """Report whether a schema node is a built-in container with type arguments.

    ``list`` is a class and validates by ``isinstance``, but ``list[int]`` is a
    generic alias, which is callable: compiled as a callable it would run
    ``list(value)``, turning ``"abc"`` into ``["a", "b", "c"]`` and checking no
    item. voluptuous does that too, but nobody writes ``list[int]`` to mean it, so
    the type arguments are validated instead, the way ``DataclassSchema`` reads the
    same annotation on a field. The check runs once per node while the schema is
    built, never while it validates.

    ``tuple[()]`` counts too: its arguments are empty, but it is the empty tuple.
    Only a bare ``typing.Tuple`` (or ``typing.List`` and friends) names no shape,
    and only a bare one has no ``__args__`` at all.
    """
    origin = get_origin(schema)
    # Only a plain class can be one of them. Asking that first keeps the set
    # lookup from hashing an origin whose metaclass refuses to be hashed.
    if type(origin) is not type or origin not in _PARAMETERIZED_CONTAINERS:
        return False

    return bool(get_args(schema)) or hasattr(schema, "__args__")


def container_from_annotation(annotation: Any, extra: ExtraPolicy) -> Any:
    """Translate a parameterized container to the schema its annotation means.

    The translation is ``DataclassSchema``'s own, so ``list[int]`` is ``[int]``,
    ``dict[str, int]`` is ``{str: int}`` and ``tuple[int, str]`` an exact pair,
    and a type argument that cannot be validated (``list[Iterable[int]]``) is
    refused with a ``SchemaError`` rather than passed unchecked.

    ``extra`` is the enclosing schema's policy, handed to a dataclass or TypedDict
    among the type arguments. The default policy is passed as None, which means
    nobody chose one, so a TypedDict's own PEP 728 declaration still applies.

    Only one level is translated. A parameterized container among the items or
    values stays as written and is translated when its own turn comes, so the
    codecs, and a custom serializer there, meet ``list[int]`` in
    ``list[list[int]]`` as the author wrote it.
    """
    from probatio.dataclass_schema import (  # noqa: PLC0415
        _annotation_to_schema,
        _list_or_tuple,
        exact_positions,
    )

    chosen = None if same_extra_policy(extra, PREVENT_EXTRA) else extra

    def item_schema(argument: Any) -> Any:
        if is_parameterized_container(argument):
            return argument
        return _annotation_to_schema(argument, {}, chosen)

    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is dict and len(args) == 2:
        key_type, value_type = args
        return {_annotation_to_schema(key_type, {}, chosen): item_schema(value_type)}
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        return _list_or_tuple(item_schema(args[0]))
    # Asked by identity: ``in`` would run each argument's ``__eq__``, which a
    # metaclass may make raise, or answer with code of its own.
    if origin is tuple and not any(argument is Ellipsis for argument in args):
        return exact_positions([item_schema(argument) for argument in args], chosen)
    if origin in (list, set, frozenset) and len(args) == 1 and args[0] is not Ellipsis:
        element = item_schema(args[0])
        if origin is list:
            return [element]
        return {element} if origin is set else frozenset([element])

    # ``list[...]``, which names no item type, and any shape the translator refuses.
    return _annotation_to_schema(annotation, {}, chosen)


# The order in which the keys that match rather than name are tried against a
# data key no literal key took. It is voluptuous's order, with one exception: an
# ``Extra`` goes last, also inside a marker like ``Optional``. voluptuous means
# that too, but ranks ``Extra`` with the callables, because it is one. A
# ``Remove`` goes first whatever it holds: when its value does not match it
# passes the key on, so it takes nothing from the keys after it.
_REMOVE_KEY, _MARKER_KEY, _CALLABLE_KEY, _TYPE_KEY, _EXTRA_KEY = range(5)


def matching_rank(key: Any, *, catches_all: bool) -> int:
    """Where a matching key stands in the order the engine tries them.

    ``key`` is the key as written in the schema, and ``catches_all`` says whether
    it resolves to ``Extra``. Lower is tried earlier. The encoders read the same
    rank, so that a document never assumes an order the engine does not follow.
    """
    if isinstance(key, Remove):
        return _REMOVE_KEY
    if catches_all:
        return _EXTRA_KEY
    if isinstance(key, Marker):
        return _MARKER_KEY
    if isinstance(key, type):
        return _TYPE_KEY
    return _CALLABLE_KEY


def _candidates(schema: dict[Any, Any], ctx: CompileCtx) -> list[_Candidate]:
    """Compile a mapping's items, with the matching keys in the order they are tried.

    A literal key is found by lookup, so where it sits does not matter for
    matching. It does matter for the order defaults are applied and missing keys
    are reported in, so every literal key keeps its place: the matching keys are
    reordered among the positions they already hold. Keys of one rank stay in the
    order they were written.
    """
    candidates = [
        _make_candidate(key, value_schema, ctx) for key, value_schema in schema.items()
    ]

    positions = [
        position
        for position, candidate in enumerate(candidates)
        if not candidate.is_literal
    ]
    if len(positions) > 1:
        keys = list(schema)
        ranked = sorted(
            positions,
            key=lambda position: matching_rank(
                keys[position], catches_all=candidates[position].key_schema is Extra
            ),
        )
        reordered = [candidates[position] for position in ranked]
        for position, candidate in zip(positions, reordered, strict=True):
            candidates[position] = candidate

    return candidates


def _compile_dict(schema: dict[Any, Any], ctx: CompileCtx) -> CompiledSchema:
    """Compile a mapping schema into a candidate-matching validator."""
    return _MappingValidator(_candidates(schema, ctx), ctx.extra)


def _compile_object(schema: Object, ctx: CompileCtx) -> CompiledSchema:
    """Compile an Object schema: validate attributes, then rebuild the object."""
    candidates = _candidates(schema, ctx)
    mapping = _MappingValidator(candidates, ctx.extra, invalid_msg="object value")
    return _ObjectValidator(mapping, schema.cls)


def _compile_sequence(schema: Collection[Any], ctx: CompileCtx) -> CompiledSchema:
    """Compile a sequence or set; each item must match one element schema.

    A ``Remove`` element matches like its wrapped schema, but a matching item
    is dropped from the result instead of kept (voluptuous semantics), so
    ``[Remove(1), int]`` strips every ``1`` and validates the rest.
    """
    element_checks: list[CompiledSchema] = []
    remove_flags: list[bool] = []
    element_schemas: list[Any] = []
    for element in schema:
        if isinstance(element, Remove):
            element_checks.append(_compile_removed_element(element.schema, ctx))
            remove_flags.append(True)
        else:
            element_checks.append(compile_node(element, ctx))
            remove_flags.append(False)
        element_schemas.append(_snapshot_compiled(element, element_checks[-1]))

    # Match on the broad category (list/tuple/set/frozenset), not the schema's
    # exact type, so a schema written as a namedtuple instance still accepts a
    # plain tuple (voluptuous semantics). A namedtuple is a tuple subclass, so
    # it lands on ``tuple``.
    schema_type = type(schema)
    base_type = next(
        base for base in (list, tuple, set, frozenset) if issubclass(schema_type, base)
    )
    return _SequenceValidator(
        base_type, element_checks, remove_flags, tuple(element_schemas)
    )


def _compile_removed_element(schema: Any, ctx: CompileCtx) -> CompiledSchema:
    """Compile the schema a ``Remove`` sequence element wraps.

    A plain element inherits the enclosing schema's ``required`` and ``extra``,
    but voluptuous compiles a ``Remove`` element under the defaults whatever the
    enclosing schema says: a mapping in it never requires a key and rejects one
    it does not declare. So it gets a build state of its own. Only ``uses_self``
    flows back, so a ``Self`` inside still reaches the enclosing schema.
    """
    removed_ctx = CompileCtx(PREVENT_EXTRA, required=False)
    compiled = compile_node(schema, removed_ctx)
    ctx.uses_self = ctx.uses_self or removed_ctx.uses_self

    return compiled


def _snapshot_compiled(declaration: Any, compiled: CompiledSchema) -> Any:
    """Return the snapshot of ``declaration``, which just compiled to ``compiled``.

    A list compiles to a sequence validator that already holds a snapshot of its
    elements, so this reuses that rather than copying the subtree again. Copying
    it at every level would make deep nesting quadratic.
    """
    if isinstance(declaration, list) and isinstance(compiled, _SequenceValidator):
        return list(compiled._element_schemas)  # noqa: SLF001
    return snapshot_declaration(declaration)


def snapshot_declaration(declaration: Any) -> Any:
    """Return ``declaration`` with every list in it copied, for the code generator.

    The engine compiles a declaration once, at build time. The code generator
    reads it later, when it inlines, and a list the caller still holds may have
    changed by then. Generated code would check the new list while the engine it
    falls back to checks the old one. A copy of each list the generator walks
    closes that gap. Nothing else is copied: a validator is the caller's object,
    and the combinators the generator inlines keep a snapshot of their own.
    """
    if isinstance(declaration, list):
        return [snapshot_declaration(element) for element in declaration]
    return declaration


# A class's MRO, namespace, and name, read through ``type``'s own descriptors.
# ``cls.__mro__`` and ``vars(cls)`` go through the metaclass, which may be a
# caller's code; these read the same slots without asking it.
MRO_OF = type.__dict__["__mro__"]
NAMESPACE_OF = type.__dict__["__dict__"]
QUALNAME_OF = type.__dict__["__qualname__"]

# Not found on any class in the MRO (``None`` is a value a class may hold).
_ABSENT = object()

# The package's own directory, for ``warnings.warn(skip_file_prefixes=...)``. A
# warning about the caller's code is raised from deep inside a build (a nested
# schema, a combinator branch), at a depth no fixed ``stacklevel`` matches, so it
# skips every Probatio frame instead and lands on the caller's line. The trailing
# separator keeps a sibling like ``probatio_extras`` from matching.
PACKAGE_DIR = f"{Path(__file__).parent}{os.sep}"

# The start of every warning about a voluptuous compile hook Probatio never calls,
# so a ``filterwarnings`` message pattern can match them all.
VOLUPTUOUS_HOOK_WARNING = "Probatio never calls the voluptuous compile hook"

# Classes already warned about for ``__voluptuous_compile__``, so the warning fires
# once per class, not once per schema that uses it. Weak, so having been warned
# about does not keep a class alive.
_WARNED_VOLUPTUOUS_HOOK: weakref.WeakSet[type] = weakref.WeakSet()


def _is_sequence_subclass(cls: type) -> bool:
    """Whether a sequence schema's class is a subclass, not a built-in one.

    Compared by identity: a subclass may have a metaclass that forbids hashing,
    so its class cannot be looked up in a set.
    """
    return (
        cls is not list and cls is not tuple and cls is not set and cls is not frozenset
    )


def _warn_voluptuous_hook(cls: type) -> None:
    """Warn, once per class, when ``cls`` has voluptuous's ``__voluptuous_compile__``.

    voluptuous calls the hook on a schema node while compiling, so the node decides
    how it validates. Probatio's compiler does not, and the node validates as if
    the hook were not there; the warning says so instead of staying silent.

    It runs for every node of every build, so the common case (no hook) has to be
    cheap: ``hasattr`` on the class is one cached type lookup, where walking the
    class dictionaries costs ten times as much. Like the ``__probatio_validate__``
    and ``__probatio_safe__`` reads in the same walk, it can run the class's own
    code: a metaclass ``__getattr__``, or a descriptor named after the hook. This
    is a diagnostic, so whatever that code raises must not fail a build that
    would have worked without it: such a class is taken to have no hook.
    """
    try:
        hooked = hasattr(cls, "__voluptuous_compile__")
    except Exception:  # noqa: BLE001 - the class's own code, see above
        return

    if not hooked:
        return

    # A class with a custom metaclass may be unhashable, or equal to another
    # class, so it stays out of the set. It then warns per build, which the
    # warnings module itself narrows to once per place.
    remember = type(cls) is type
    if remember and cls in _WARNED_VOLUPTUOUS_HOOK:
        return

    name = QUALNAME_OF.__get__(cls)
    message = (
        f"{VOLUPTUOUS_HOOK_WARNING} {name}.__voluptuous_compile__, so a schema "
        f"that uses {name} validates as if the hook were not there; write a "
        "callable validator, or define __probatio_validate__ on a type, instead"
    )
    warnings.warn(message, UserWarning, skip_file_prefixes=(PACKAGE_DIR,))

    # Remembered only once the warning went out: with warnings turned into
    # errors the line above raises, and a second build has to raise again.
    if remember:
        _WARNED_VOLUPTUOUS_HOOK.add(cls)


def _class_attribute(cls: type, name: str) -> Any:
    """Return ``name`` as the first class in ``cls``'s MRO defines it, or ``_ABSENT``.

    Only class dictionaries are read, so no descriptor, ``__getattr__``, or
    metaclass hook runs.
    """
    for klass in MRO_OF.__get__(cls):
        namespace = NAMESPACE_OF.__get__(klass)
        if name in namespace:
            return namespace[name]
    return _ABSENT


def reads_default_live(marker: DefaultMarker, *, required: bool) -> bool:
    """Whether the engines read ``marker.default`` each time its key is missing.

    The default is read at validation time, not copied at build, so a default
    reassigned later or computed by a property applies (voluptuous semantics).
    Reading it costs every validation that finds the key missing, so it is only
    done for a marker that has a default, or can come to have one:

    - a required key (``Required``, or an ``Alias`` with ``required=True``): it is
      checked on every validation anyway, and a default decides whether a
      missing one is an error;
    - a marker whose class defines ``default`` as a data descriptor, such as a
      property computing it from runtime context, or a ``__slots__`` entry;
    - a marker that has a default now, stored on the instance or on its class.

    That leaves one case unread: an optional marker built with no default that is
    assigned one afterwards. This is a documented deviation from voluptuous.

    A property is recognized from the class dictionaries, without calling it, so
    a default that is computed is never computed at build time.
    """
    if required:
        return True

    marker_type = type(marker)
    if stores_its_default(marker):
        # Probatio's own markers keep ``default`` on the instance only, so the
        # class walk below would find nothing; skipping it keeps the build cheap.
        # A plain read, not ``marker.__dict__``: asking an instance for its
        # dictionary makes Python build one, at a cost in memory per marker.
        return not isinstance(marker.default, Undefined)

    on_class = _class_attribute(marker_type, "default")
    if on_class is not _ABSENT:
        descriptor_type = type(on_class)
        if (
            _class_attribute(descriptor_type, "__set__") is not _ABSENT
            or _class_attribute(descriptor_type, "__delete__") is not _ABSENT
        ):
            # A data descriptor wins over the instance dictionary, and may compute
            # a different default on every read.
            return True

    # Anything else resolves to a stored value, on the instance or on the class,
    # which a plain read returns as it stands.
    return not isinstance(marker.default, Undefined)


# Markers that mean more than "present or not". A class deriving from one of them
# (``Inclusive`` and ``Exclusive`` are ``Optional``) takes the general path, which
# knows what each one adds.
_COMPOSED_MARKERS = (Inclusive, Exclusive, Alias, Remove, Forbidden, Secret)

# What ``_make_candidate`` files a key under when it is not a marker at all.
_BARE_KEY = object()


def _subclass_presence(key: Marker) -> type[Marker] | None:
    """Return ``Required`` or ``Optional`` for a subclass that is just that, else None.

    Home Assistant and ESPHome subclass both to carry metadata the engine never
    reads. Such a marker around a bare key resolves to the same facets as its
    base, so it can skip the same work. A subclass that also derives from a marker
    with more meaning, or wraps another marker, cannot.
    """
    if not isinstance(key, (Required, Optional)) or isinstance(key, _COMPOSED_MARKERS):
        return None
    if isinstance(key.schema, Marker):
        return None
    return Required if isinstance(key, Required) else Optional


def _make_candidate(  # noqa: PLR0915 - one inline branch per kind of key, see below
    key: Any, value_schema: Any, ctx: CompileCtx
) -> _Candidate:
    """Turn one ``schema`` item into a compiled candidate."""
    if key is Extra:
        # A catch-all: it matches any key (its check_key returns the key
        # unchanged) and validates the value, so unmatched keys are kept and
        # checked rather than rejected by the extra-key policy.
        return _Candidate(
            key_schema=Extra,
            check_key=_match_any_key,
            check_value=compile_node(value_schema, ctx),
            required=False,
            default_marker=None,
            remove=False,
            is_literal=False,
        )

    # Classify the key's markers into facets: the presence marker that governs
    # it, the bare key underneath, whether it is ``Secret`` (redact its value on
    # failure), the message, the marker whose default fills it in (read when the
    # key is missing, never here), and whether it is required. ``Required``
    # and ``Optional`` dominate real schemas, so they, and a subclass that only
    # adds metadata, skip both the isinstance ladder and the chain resolver. The
    # exact types are asked inline, since a call per key is a measurable share of
    # a build. Everything else (the other markers, a lone ``Secret``, or markers
    # nested to compose facets like ``Optional(Secret("password"))``) takes the
    # general path: resolve the chain, then classify with the full ladder.
    # ``marker`` is typed ``Any`` so the facet-specific attributes
    # (``group_of_exclusion``, ``input_names``) read cleanly under their guards.
    marker: Any
    presence: object  # Required, Optional, _BARE_KEY, or None for the general path
    is_alias = is_remove = is_forbidden = is_exclusive = is_inclusive = False
    key_type = type(key)
    if key_type is Required or key_type is Optional:
        presence = None if isinstance(key.schema, Marker) else key_type
    elif isinstance(key, Marker):
        presence = _subclass_presence(key)
    else:
        presence = _BARE_KEY

    if presence is _BARE_KEY:
        marker = None
        key_schema = key
        secret = False
        msg = None
        is_required = False
        default_marker = None
        required = ctx.required
    elif presence is not None:
        marker = key
        key_schema = key.schema
        secret = False
        msg = key.msg
        # An ``Optional`` is never required, even in a ``required=True`` schema.
        is_required = presence is Required
        default_marker = key
        required = is_required
    else:
        facets = resolve_key(key)
        marker = facets.marker
        key_schema = facets.key
        secret = facets.secret
        msg = facets.msg
        # Subtypes are honored (Inclusive and Exclusive are Optional), so the
        # dispatch stays correct for a custom marker subclass too.
        is_required = isinstance(marker, Required)
        is_optional = isinstance(marker, Optional)
        is_alias = isinstance(marker, Alias)
        is_remove = isinstance(marker, Remove)
        is_forbidden = isinstance(marker, Forbidden)
        is_exclusive = isinstance(marker, Exclusive)
        is_inclusive = isinstance(marker, Inclusive)
        if marker is None:
            # A key wrapped only in ``Secret`` carries no presence semantics.
            default_marker = None
            required = ctx.required
        else:
            default_marker = (
                marker if (is_required or is_optional or is_alias) else None
            )
            # An Alias carries its own required flag and is self-contained, so a
            # schema-wide ``required`` does not force it (like Optional).
            required = (
                is_required
                or (is_alias and marker.required)
                or (
                    ctx.required
                    and not (is_optional or is_remove or is_forbidden or is_alias)
                )
            )

    if default_marker is not None and not reads_default_live(
        default_marker, required=required
    ):
        # No default now and no way to get one at validation time: the key is
        # never filled in, so the engines need not look at it when it is missing.
        default_marker = None

    # A ``Secret`` around a type or callable key is rejected inside
    # ``resolve_key`` (the general path above), so it never reaches here.
    if type(key_schema) is str:
        # The overwhelmingly common key shape: a plain string is a literal (not
        # a type, not callable), so skip the classification and the ``compile_node``
        # dispatch ladder it would walk to reach the same equality check.
        #
        # A literal key is found by a dict lookup in the engine, which never
        # calls its key check. A closure per key would be built, and kept for
        # the life of the schema, to do nothing, so they all share one stand-in.
        is_literal = True
        check_key: CompiledSchema = _literal_key_is_looked_up
    else:
        is_literal = not (isinstance(key_schema, type) or callable(key_schema))
        check_key = compile_node(key_schema, ctx)
    check_value = compile_node(value_schema, ctx)

    return _Candidate(
        key_schema=key_schema,
        check_key=check_key,
        check_value=check_value,
        required=required,
        default_marker=default_marker,
        remove=is_remove,
        forbidden=is_forbidden,
        is_literal=is_literal,
        secret=secret,
        exclusive_group=(marker.group_of_exclusion if is_exclusive else None),
        exclusive_required=(marker.group_required if is_exclusive else False),
        inclusive_group=(marker.group_of_inclusion if is_inclusive else None),
        msg=msg,
        value_type=getattr(check_value, "checked_type", None),
        key_type=getattr(check_key, "checked_type", None),
        complex_keys=(
            # Required(Any("a", "b")): the candidate keys, so a "none present"
            # failure can report "at least one of [...] is required". Read by
            # attribute to avoid importing Any (circular with combinators).
            list(key_schema.validators)
            if is_required and getattr(key_schema, "is_complex_key", False)
            else None
        ),
        alias_input_names=marker.input_names if is_alias else (),
        # Only a list needs the snapshot, so the common value skips the call.
        value_schema=(
            _snapshot_compiled(value_schema, check_value)
            if isinstance(value_schema, list)
            else value_schema
        ),
    )


def _compile_self() -> CompiledSchema:
    """Compile a ``Self`` reference to a deferred call to the root schema.

    ``Self`` as a direct mapping value or sequence element is compiled within
    the enclosing schema, and binds to it immediately. Inside a combinator
    (``Any(Self, ...)``) it is compiled eagerly as its own ``Schema(Self)``,
    so it has no enclosing mapping yet; it is deferred and resolved at
    validation time. A bare ``Schema(Self)`` (Self with nothing around it) has
    no enclosing schema at all and is a definition error.
    """
    # Inside a combinator, Self always defers to the root being validated. A
    # combinator compiles its branches before the enclosing schema exists, so
    # any _COMPILING_ROOT reached here is an intermediate branch schema, not the
    # schema Self refers to. In Any({key: Self}, str) the dict branch compiles
    # as its own Schema and would capture Self; binding to it would trap the
    # recursion in that one branch, so a string leaf never falls through to the
    # sibling str branch. Deferring re-runs the whole combinator instead.
    if _COMPILING_FOR_COMBINATOR.get():
        return _deferred_self

    root = _COMPILING_ROOT.get()
    # The declaration the root is building, not its live ``schema``: a deferred
    # subclass may have put something else on that attribute since.
    if root is not None and root._build_declaration()[0] is not Self:  # noqa: SLF001
        # Direct Self: bind to the enclosing schema now.
        def validate(data: Any) -> Any:
            """Validate recursively against the enclosing schema, depth-guarded."""
            with recursion_guard():
                # root is the enclosing Schema; reading its compiled engine
                # here lets recursion follow whatever engine it is now on.
                return root._compiled(data)  # noqa: SLF001

        return validate

    # A bare Schema(Self), or Self wrapped by a validator that compiles it
    # outside a combinator: there is no enclosing schema to resolve against.
    message = (
        "Self must be a mapping value, sequence element, or combinator "
        "branch, not a schema on its own"
    )
    raise SchemaError(message)


def _compile_type(schema: type) -> CompiledSchema:
    """Compile a type into an isinstance check, or its self-validation (ADR-007).

    A type that knows how to validate a raw value of itself takes precedence
    over the bare ``isinstance``: a ``__probatio_validate__`` classmethod is
    used as the validator (normalized like any callable), and an ``Enum``
    subclass gets value-or-member coercion. Everything else returns a
    ``_TypeCheck``, whose ``checked_type`` the mapping and sequence engines
    read to inline the ``isinstance`` into their loops and skip a call per
    value. Called directly (when not inlined) it behaves like the closure.
    """
    # ``float`` honors the numeric tower (an ``int`` is accepted and normalized),
    # a deliberate deviation from voluptuous's bare ``isinstance`` (ADR-017).
    if schema is float:
        return _FLOAT_CHECK
    # ``type(schema) is type`` excludes metaclass instances, whose custom
    # ``__eq__``/``__hash__`` could otherwise spoof a builtin in the lookup.
    if (
        type(schema) is type
        and (cached := _BUILTIN_TYPE_CHECKS.get(schema)) is not None
    ):
        return cached

    _warn_voluptuous_hook(schema)
    protocol: SelfValidateHook | None = getattr(schema, "__probatio_validate__", None)
    if callable(protocol):
        return _compile_callable(protocol)
    if issubclass(schema, Enum):
        return _EnumCheck(schema)

    _refuse_typeddict(schema)

    return _TypeCheck(schema)


def _refuse_typeddict(schema: type) -> None:
    """Refuse a TypedDict class used where a type means an instance check.

    Python allows no ``isinstance`` on a TypedDict, so the check would raise a
    ``TypeError`` on the first value it met, in the middle of a validation.
    Refusing it when the schema is built names the mistake and the way out.
    """
    from probatio.dataclass_schema import _is_typeddict  # noqa: PLC0415

    try:
        is_typeddict = _is_typeddict(schema)
    except Exception:  # noqa: BLE001 - a caller's metaclass may raise anything
        # Asking reads the type's class, which a metaclass may refuse. A type
        # that odd is no TypedDict, and it was accepted before this check.
        return

    if is_typeddict:
        name = schema.__name__
        message = (
            f"{name} is a TypedDict, which cannot be checked with isinstance; "
            f"use TypedDictSchema({name}) to validate against its fields"
        )
        raise SchemaError(message)


def _compile_callable(schema: Callable[[Any], Any]) -> CompiledSchema:
    """Compile a callable validator, normalizing the errors it may raise."""

    def validate(data: Any) -> Any:
        """Run the callable, turning a ValueError into an Invalid.

        A standard-library or user callable raises ``ValueError`` with a
        reason ("invalid isoformat string", say); ``invalid_from_value_error``
        keeps that reason in the message.
        """
        try:
            return schema(data)
        except Invalid:
            raise
        except ValueError as exc:
            raise invalid_from_value_error(exc) from exc

    return validate


def invalid_from_value_error(exc: ValueError) -> ValueInvalid:
    """Build the ``ValueInvalid`` a ``ValueError`` from user code turns into.

    voluptuous discards the exception's reason and reports a bare "not a valid
    value"; probatio keeps it, so the message tells you why. The detail is
    appended only when the exception carries one (carry-forward of voluptuous
    issue #417). Shared by the callable guard and the fused dataclass engine, which
    must report a constructor's ``ValueError`` exactly as the guard does.
    """
    if detail := str(exc):
        return ValueInvalid(
            translation_key="not_a_valid_value_detail",
            placeholders={"detail": detail},
        )

    return ValueInvalid(translation_key="not_a_valid_value")


def _literal_key_is_looked_up(data: Any) -> Any:
    """Stand in for the key check of a literal string key, which nothing calls.

    The mapping engine matches a literal key through its lookup table and only
    runs a key check for the keys that match by type or by callable. Should that
    ever change, this says so at once, where a silent pass would let every key
    through.
    """
    message = (
        "the key check of a literal mapping key was called; literal keys are "
        f"matched by lookup, not checked (got {data!r})"
    )
    raise RuntimeError(message)


def _compile_literal(schema: Any) -> CompiledSchema:
    """Compile a literal into an equality check."""

    def validate(data: Any) -> Any:
        """Require the value to equal the literal."""
        if data != schema:
            raise ScalarInvalid(translation_key="not_a_valid_value")
        return data

    return validate


def _compile_nested_schema(schema: Any) -> CompiledSchema | None:
    """Compile a nested ``Schema`` node to its interpreted engine, or ``None``.

    A composed schema (a prebuilt ``Schema`` reused as a mapping value or sequence
    element, the way large applications assemble config schemas) would otherwise
    compile as an arbitrary callable: a ValueError guard around the full
    ``Schema.__call__``, several frames per matched value. When the inner engine
    is the mapping or sequence validator, the wrapping adds nothing: those engines
    raise ``MultipleInvalid`` for value failures exactly as ``__call__`` would
    surface it, and their bare wrong-type error aggregates identically because the
    enclosing engine flattens a ``MultipleInvalid`` to the same leaves. So the
    enclosing schema calls the engine itself, the same object an inline dict value
    compiles to.

    That is the interpreted engine, not whatever the inner schema runs now. Calling
    the inner schema's compiled validator from an interpreted engine is what made a
    failure exponential: a compiled inner reruns its own interpreted engine on a
    failure, which calls the compiled schema one level down, and so on, twice the
    work per level. An enclosing schema that compiles generates the inner engine
    along with itself instead, like an inline dict, so a failure reruns the
    interpreted engine once, from the outermost schema.

    Inside a combinator the engine is called the way ``Schema.__call__`` calls it,
    behind the guard any callable gets, because voluptuous resolves
    ``Any(Schema({...}), float)`` on a miss to the branch's own error, and the
    ``MultipleInvalid`` that ``__call__`` raises is what preserves that; the bare
    engine would turn it into the combined ``AnyInvalid``.

    ``None`` means "keep the wrapper", in five cases. For an inner that opted out
    with ``compile=False``, which stays interpreted in every composition. For a
    ``Self``-using inner, whose ``__call__`` records the active root that ``Self``
    resolves against. For a subclass that overrides ``__call__``, where the
    override is the whole point of the instance. For an engine that is not a
    mapping or a sequence, which never compiles, so its ``__call__`` already runs
    it. And inside a combinator, for a schema that holds no other schema: its own
    rerun is all a failure costs.
    """
    # A subclass that overrides ``__call__`` post-processes (or replaces) what
    # validation returns, and voluptuous runs that override in every position
    # because it compiles a nested Schema as a plain callable. Delegating to the
    # engine would skip it, silently: the data comes back unprocessed and nothing
    # says so. So keep the wrapper and call the instance (issue #350).
    # ``compile=False`` promises the schema stays interpreted whatever compiles
    # around it; its ``__call__`` runs only the interpreted engine, so calling it
    # cannot cascade a rerun either.
    if (
        type(schema).__call__ is not _SCHEMA_CLS.__call__
        or schema._compile_requested is False  # noqa: SLF001
    ):
        return None

    # A lazily-deferred inner must build now: its ``_uses_self`` and engine are read
    # here to decide the delegation, so a half-built one cannot be reasoned about.
    schema._ensure_built()  # noqa: SLF001
    if schema._uses_self:  # noqa: SLF001
        return None
    engine = schema._nesting_engine()  # noqa: SLF001
    if not isinstance(engine, (_MappingValidator, _SequenceValidator)):
        return None

    if _COMPILING_FOR_COMBINATOR.get():
        # A schema that holds no other schema reruns only itself on a failure, so
        # its own validator, compiled or not, is safe to call and keeps a branch
        # like ``Any(Schema({...}), str)`` as fast as that schema is.
        if not _holds_nested_schema(schema.schema):
            return None
        return _compile_callable(_called_as_schema(engine))
    return engine


def _holds_nested_schema(declaration: Any) -> bool:
    """Report whether a declaration holds a ``Schema`` anywhere inside it.

    The walk follows mappings, collections, and the children any wrapper exposes
    through ``child_schemas`` (a combinator, ``Maybe``, ``Msg``). Iterative, with a
    seen set, so a long or shared declaration costs one visit per node and never
    the Python stack.
    """
    pending = [declaration]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        # A type is a leaf, and by far the most common one.
        if isinstance(node, type) or id(node) in seen:
            continue
        seen.add(id(node))

        if isinstance(node, _SCHEMA_CLS):
            return True
        if isinstance(node, dict):
            pending.extend(node.keys())
            pending.extend(node.values())
        elif isinstance(node, (list, tuple, set, frozenset)):
            pending.extend(node)
        else:
            pending.extend(child_schemas(node))

    return False


def secret_keys(declaration: Any, extra: ExtraPolicy) -> frozenset[Any]:
    """Return every mapping key a declaration marks ``Secret``, at any depth.

    An error the mapping engine raises under a secret key is scrubbed there, but
    an error on a container that holds one (a cross-field check in an ``All``, a
    ``Length`` on the parent) carries no such mark, and ``humanize_error`` prints
    that container. It reads these keys to mask their values in it, so a secret
    key counts under every name the input may spell it with, its aliases
    included. The walk follows mappings, collections, nested ``Schema``
    instances, a marker used as a sequence element (``Remove``), the arguments
    of a parameterized annotation (``list[Annotated[dict, account]]``), and the
    children any wrapper exposes through ``child_schemas``. Iterative, with the
    nodes it has seen, like ``_holds_nested_schema``. ``extra`` is the policy of
    the schema the declaration belongs to, which a translation needs; a schema
    nested in it is read under its own.
    """
    found: set[Any] = set()
    pending = [(declaration, extra)]
    # The nodes themselves are kept, not only their ids: a translation below is
    # a temporary, and the id of one that was freed could be handed to the next.
    # A node counts once per policy it is met under: an annotation shared by
    # two schemas may translate under one policy and not under the other.
    seen: dict[tuple[int, int], tuple[Any, Any]] = {}
    while pending:
        node, extra = pending.pop()
        met = (id(node), id(extra))
        if met in seen:
            continue
        seen[met] = (node, extra)

        # The walk runs while a validation is failing, and a caller's object
        # may raise anything when it is asked what it is. The error on its way
        # out is the one the caller gets, so such a node counts as holding
        # nothing.
        try:
            pending.extend(_held_by(node, extra, found))
        except Exception:  # noqa: BLE001, S112 - a caller's object may raise anything
            continue

    return frozenset(found)


def _held_by(
    node: Any, extra: ExtraPolicy, found: set[Any]
) -> list[tuple[Any, ExtraPolicy]]:
    """Return the nodes ``node`` holds, each with its policy, for ``secret_keys``.

    The keys a mapping marks ``Secret`` are added to ``found`` on the way.
    """
    # A parameterized container is translated to a schema only when its
    # turn to compile comes, so the walk translates it the same way: that
    # is where a dataclass or TypedDict among its arguments shows the keys
    # its fields mark secret.
    translated = _translated_container(node, extra)
    if translated:
        return translated

    # Any other parameterized annotation is read for what it is made of:
    # the type arguments, and for an ``Annotated`` the validators with them.
    arguments = get_args(node)
    if arguments:
        return [(argument, extra) for argument in arguments]

    if isinstance(node, type):
        return []

    return _held_by_schema(node, extra, found)


def _held_by_schema(
    node: Any, extra: ExtraPolicy, found: set[Any]
) -> list[tuple[Any, ExtraPolicy]]:
    """Return the nodes a schema node that is no annotation holds, as ``_held_by``."""
    if isinstance(node, _SCHEMA_CLS):
        # A nested schema compiled under its own policy, not the one around it.
        return [(node.schema, node.extra)]

    if isinstance(node, dict):
        held = []
        for key, value in node.items():
            names, is_secret = _unwrap_secret(key)
            if is_secret:
                found.update(names)

            # A key may be a schema of its own, matching the data's keys
            # (``{All(Object({Secret("password"): str})): int}``).
            held.append((names[-1], extra))
            held.append((value, extra))

        return held

    if isinstance(node, (list, tuple, set, frozenset)):
        return [(item, extra) for item in node]

    if isinstance(node, Marker):
        # A marker outside a mapping key: ``Remove`` as a sequence element,
        # whose schema matches the items it drops.
        return [(node.schema, extra)]

    return [(child, extra) for child in child_schemas(node)]


def _translated_container(
    node: Any, extra: ExtraPolicy
) -> list[tuple[Any, ExtraPolicy]]:
    """Return the schemas a parameterized container may mean, each with its policy.

    One under ``extra``, the policy around the node, and one under the default
    policy when that is another: a wrapper in between (``Msg``, ``Remove`` as a
    sequence element, an ``All`` that was not told otherwise) compiles its
    children under the default whatever surrounds it. Which of the two applied
    is not tracked. Reading both finds the keys of either, and a key too many
    only masks a value too many.

    Empty for anything that is no parameterized container, and when neither
    translation succeeds: the container compiled, but a TypedDict among the
    arguments may translate under one policy and not another. The walk then
    reads the raw type arguments, which a failed search for keys to mask is no
    reason to raise over, in the middle of reporting a validation error.
    """
    if not is_parameterized_container(node):
        return []

    policies = [extra]
    if not same_extra_policy(extra, PREVENT_EXTRA):
        policies.append(PREVENT_EXTRA)

    translated: list[tuple[Any, ExtraPolicy]] = []
    for policy in policies:
        try:
            translated.append((container_from_annotation(node, policy), policy))
        except Exception:  # noqa: BLE001, S112 - whatever the translation raises
            continue

    return translated


def _unwrap_secret(key: Any) -> tuple[list[Any], bool]:
    """Walk a key's marker chain, collecting its names and noting any ``Secret`` layer.

    The names are the bare key and every alias on the chain, in whichever order
    the markers nest: the input may carry the value under any of them. Not
    ``resolve_key``: the declaration compiled already, so its chains are valid,
    and this walk has no use for the other facets.
    """
    names: list[Any] = []
    is_secret = False
    while isinstance(key, Marker):
        is_secret = is_secret or isinstance(key, Secret)
        if isinstance(key, Alias):
            names.extend(key.aliases)
        key = key.schema

    names.append(key)
    return names, is_secret


def _called_as_schema(engine: CompiledSchema) -> CompiledSchema:
    """Return a call to ``engine`` that raises what ``Schema.__call__`` raises.

    That is a ``MultipleInvalid`` always: a single error, such as the one for data
    that is not a mapping, is wrapped in one.
    """

    def validate(data: Any) -> Any:
        """Run the engine, wrapping a single error the way a schema call does."""
        try:
            return engine(data)
        except MultipleInvalid:
            raise
        except Invalid as exc:
            error = exc
        # Raised outside the except block, as ``Schema.__call__`` does, so the
        # error is reported on its own rather than chained.
        try:
            raise MultipleInvalid([error])
        finally:
            del error

    return validate
