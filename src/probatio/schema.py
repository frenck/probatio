"""The Schema: compile a declarative schema once, then validate data with it.

A schema is built from plain Python: a type (``int``), a literal (``"on"``), a
callable validator, a mapping or sequence, or a nested ``Schema``, with markers
(``Required``, ``Optional``, ``Remove``, ``Exclusive``, ``Inclusive``) annotating
mapping keys.

Compilation turns the declarative schema into a single callable that takes a
value and returns the validated (and possibly normalized) result, or raises
``Invalid``. Compiling once keeps validation cheap on the hot paths.
"""

from __future__ import annotations

import threading
import warnings

# Imported at runtime, not under TYPE_CHECKING: ``Schema.__init__`` is public, so
# ``typing.get_type_hints`` must resolve its ``extra`` annotation.
from collections.abc import Callable  # noqa: TC003
from contextvars import ContextVar
from types import FunctionType, GenericAlias
from typing import TYPE_CHECKING, Any, TypeVar

# Aliased: ``Self`` in this module is the recursive-schema marker. Imported at
# runtime so ``typing.get_type_hints`` can resolve the methods that return it.
from typing import Self as TypingSelf

from probatio import _compile as _compile_module
from probatio._build_policy import BuildPolicy, get_build_policy
from probatio._codegen import compile_mapping, compile_sequence
from probatio._compile import (
    _ACTIVE_ROOT,
    _COMPILING_FOR_COMBINATOR,
    _COMPILING_ROOT,
    NAMESPACE_OF,
    PACKAGE_DIR,
    QUALNAME_OF,
    VOLUPTUOUS_HOOK_WARNING,
    CompileCtx,
    compile_node,
    secret_keys,
)
from probatio._compile_policy import CompilePolicy, get_compile_policy
from probatio._engine import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    CompiledSchema,
    _MappingValidator,
    _SequenceValidator,
    extra_policy,
    same_extra_policy,
)
from probatio.error import (
    Invalid,
    MultipleInvalid,
    SchemaError,
)
from probatio.humanize import (
    join_again,
    mask_quoted_input,
    raised_under_a_secret_key,
)
from probatio.markers import (
    Extra,
    Marker,
    Optional,
    Required,
    Self,
)

# What a schema's call is promised to return: ``Schema[Config]`` says "this returns a
# ``Config``", and a bare ``Schema`` means ``Schema[Any]``. Covariant, because a
# schema promising a ``bool`` keeps a promise of an ``int``.
#
# Type checkers see ``class Schema(Generic[ResultT_co])`` with an ``Any`` default.
# The default needs PEP 696, which ``typing.TypeVar`` only takes from Python 3.13,
# and Probatio supports 3.12 with no runtime dependencies, so checkers read the
# ``typing_extensions`` spelling (they ship its stubs, nothing is imported).
#
# The runtime does not get ``Generic`` at all. Its ``__init_subclass__`` would run
# on every Schema subclass and read the new class through its metaclass, which may
# be the caller's code, and ``Generic`` would join every Schema's MRO. Instead the
# stand-in below makes the base plain ``object``, and ``Schema.__class_getitem__``
# subscribes the way ``list[int]`` does. ``Schema[Config](...)`` and
# ``class ConfigSchema(Schema[Config])`` work, and a plain Schema is built and
# subclassed exactly as before.
if TYPE_CHECKING:
    from typing import Generic as _GenericToCheckers

    from typing_extensions import TypeVar as _DefaultedTypeVar

    from probatio._engine import ExtraPolicy

    ResultT_co = _DefaultedTypeVar("ResultT_co", covariant=True, default=Any)
else:
    ResultT_co = TypeVar("ResultT_co", covariant=True)

    class _GenericToCheckers:
        """Stand in for ``Generic`` at runtime: subscripting it gives ``object``."""

        def __class_getitem__(cls, _parameters: object) -> type:
            """Return ``object``, so the class statement gets no extra base."""
            return object


# How a Schema's validator moves: the ``_compiled`` state machine
#
# ``Schema.__call__`` runs whatever ``_compiled`` holds. What it holds only ever
# moves forward, through these states:
#
#                           __init__
#                LAZY policy   |   anything else
#              +---------------+---------------+
#              v                               |
#          DEFERRED                            |
#     _compiled = _not_built                   |
#              | first __call__, or            |
#              | _ensure_built() (*)           |
#              v                               v
#          BUILT: _build() puts the interpreted engine in _compiled,
#                 then _arm_compile() asks: compile it? (flag or policy says
#                 so, and the shape is a mapping or sequence with no Self)
#                       no |                        | yes
#                          v                        v
#                    INTERPRETED                  ARMED
#               _compiled = engine        _interpreted = engine
#                          ^              _compiled = _bootstrap
#                          |                        |
#                          | policy turned OFF      | first call: _bootstrap,
#                          | since arming           | under _BOOTSTRAP_LOCK
#                          +------------------------+
#                                 flag or ON |      | AUTO
#                                            v      v
#                                 COMPILED  <------ COUNTING
#                  _compiled = generated   call N   _compiled = _auto_counter
#                  (or the engine, when the         (N = _AUTO_COMPILE_THRESHOLD)
#                   shape does not generate)
#
#   (*) ``_ensure_built`` runs wherever the compiled form is read directly: a
#       nested schema compiled into a parent, ``compile()``, a dataclass or
#       TypedDict schema binding its recursive reference.
#
# A deferred subclass also parks the arguments its ``__init__`` received in
# ``_deferred_declaration`` and builds from those, not from its live attributes;
# ``_build`` drops them once the walk succeeds.
#
# ``compile()`` jumps from DEFERRED, INTERPRETED or ARMED straight to COMPILED.
# From COUNTING a plain ``Schema`` stays put: the counter is not an engine the
# generator reads, so it keeps counting and compiles at call N as usual. A
# ``DataclassSchema`` (which overrides ``_compilable`` and ``_compile_from`` to
# generate from its inner mapping) does compile there, with the counter as its
# bail-out fallback, until call N replaces it once more.
#
# Who moves it: only ``Schema`` writes this state. ``__init__``, ``_build`` and
# ``_arm_compile`` set it up; ``_install_validator`` makes every move after that;
# ``_replace_interpreted`` is the one entry point for another module (the dataclass
# schema swapping in its fused validate-and-construct engine while it is built).
# Everyone else only reads: ``_interpreted_validator()`` and ``_nesting_engine()``
# while compiling a parent (the second also finds the engine ``_install_validator``
# kept in ``_engine`` once the schema left ARMED), and ``_compiled`` itself on the
# validation path, which stays a plain attribute read because it is the hot path (a
# method call there costs a frame per nested value, and recursive ``Self``
# validation budgets its stack in frames).
#
# Invariants:
#
# - ``_interpreted`` is in the instance dict exactly while the schema is ARMED.
#   ``_install_validator`` stores the new validator before it drops
#   ``_interpreted``, so a lock-free reader that finds ``_interpreted`` gone also
#   finds ``_compiled`` final.
# - ``_built`` flips from False to True once (under ``_BUILD_LOCK`` when deferred),
#   and ``_uses_self`` is final from then on. The interpreted engine is final once
#   the schema is handed to its caller (the dataclass fuse happens before that).
# - A combinator or recursive reference may capture ``_compiled`` while it is
#   still ``_bootstrap`` or the counter. Both delegate forever, so a stale capture
#   is slower by one call, never wrong.
# - Threads: the build and the ARMED resolution are each serialized by their lock.
#   The AUTO counter is not, on purpose (see ``_auto_counter``): two threads can
#   both reach N and compile twice, to the same result. ``compile()`` takes no
#   lock, so call it before sharing a schema across threads, not while it races
#   its own first validation.

# ``_COMPILING_ROOT``/``_COMPILING_FOR_COMBINATOR`` (compile time) and
# ``_ACTIVE_ROOT`` (validation time) live in ``_compile`` alongside the walk that
# reads them; ``Schema`` imports them to set the root it is building or validating.

# The context passed to ``schema(data, context=...)``, visible to any validator
# during the call through ``current_context()``. Default None, and only set when a
# call actually passes a context, so the common path pays nothing. A nested call
# that passes its own context overrides it for that subtree; one that passes none
# inherits the enclosing call's.
_VALIDATION_CONTEXT: ContextVar[Any] = ContextVar(
    "probatio_validation_context",
    default=None,
)

# True while ``compile_schema`` builds a combinator branch, whose compiled form it
# reads immediately. Such a schema must build eagerly even under the LAZY policy.
# (The dataclass and TypedDict builders do not set it: they force their schemas to
# build with ``_ensure_built`` instead.)
_INTERNAL_BUILD: ContextVar[bool] = ContextVar(
    "probatio_internal_build",
    default=False,
)


class _InheritContext:
    """Sentinel default for ``context``: inherit the enclosing call's context.

    It lets an *omitted* ``context`` (inherit) be told apart from an explicit
    ``context=None`` (set the context to ``None`` for this subtree, clearing any
    inherited one). ``None`` cannot serve as that marker, since it is also a valid
    context value a caller may want to set.
    """

    def __repr__(self) -> str:
        """Render readably in the call signature."""
        return "<inherit>"


_INHERIT_CONTEXT = _InheritContext()


def current_context() -> Any:
    """Return the context of the active ``schema(data, context=...)`` call, or None.

    A validator (a custom callable, or any built-in) can read this to validate
    against per-call state, like a set of allowed values supplied when the schema
    is called rather than when it is built. It is ``None`` when no context was
    passed, so a context-reading validator decides what an absent context means.
    """
    return _VALIDATION_CONTEXT.get()


# Anything usable as a schema (a type, literal, callable, container, or Schema).
# Exposed for type annotations, mirroring voluptuous.
type Schemable = Any

# The extra-key constants, CompiledSchema, and Schema make up this module's
# public surface; the constants and type live in _engine and are re-exported.
__all__ = [
    "ALLOW_EXTRA",
    "PREVENT_EXTRA",
    "REMOVE_EXTRA",
    "CompiledSchema",
    "Schema",
    "Schemable",
    "current_context",
]


# The extra-key policy rendered as its public name, for ``repr`` (matches
# voluptuous, which shows the policy a Schema was built with).
_EXTRA_TO_NAME = {
    PREVENT_EXTRA: "PREVENT_EXTRA",
    ALLOW_EXTRA: "ALLOW_EXTRA",
    REMOVE_EXTRA: "REMOVE_EXTRA",
}


def _extra_name(extra: ExtraPolicy) -> str:
    """Name an extra policy for ``repr``: a constant by its public name.

    A callable reads as the name it was written under; one without a name (a
    ``functools.partial``, a callable instance) falls back to its own repr.
    """
    if isinstance(extra, int):
        return _EXTRA_TO_NAME.get(extra, "??")

    name = getattr(extra, "__qualname__", None)
    return name if isinstance(name, str) else repr(extra)


# Under the AUTO policy, a schema validates interpreted until it has been called
# this many times, then compiles once. Compiling saves roughly 1 us per validation,
# but the cost is sharply asymmetric: the first schema of a shape pays the full code
# generation (~430 us, break-even ~360 calls), while every later schema of the same
# shape reuses the cached code object (see _codegen._compile_source) and pays only
# ~20 us (break-even ~20 calls). So compiling almost never pays for one schema on its
# own; it pays through reuse, the first instance populating the cache for the rest.
# A single conservative "recurring, not a one-shot" threshold captures that: the
# first-of-shape gambles here, and if the shape recurs the others ride the cache.
#
# Making this shape-aware (compile sooner when the shape is already cached) was
# measured and rejected: knowing whether a shape is cached needs its source string,
# the cache key, so the probe has to build the source, which costs about as much as a
# cache-hit compile itself. There is no cheap "should I compile yet" check, so a flat
# threshold beats a probe. It is an internal default, not tunable.
_AUTO_COMPILE_THRESHOLD = 50

# Serializes the one-time bootstrap transition (the pop of ``_interpreted`` and the
# swap of ``_compiled``) so two threads hitting a cold schema at once cannot leave one
# of them re-entering ``_bootstrap`` against a half-swapped ``_compiled``. It is held
# only for that swap, never for validation itself, so the steady state and the AUTO
# counter stay lock-free; a module-level lock keeps armed schemas from each carrying
# their own. Concurrency is documented on the Performance page.
_BOOTSTRAP_LOCK = threading.Lock()

# Serializes a lazy schema's first build across threads. Reentrant, because building
# one schema recursively forces any lazily-deferred nested schema to build (a nested
# mapping reused as a value), which re-enters on the same thread; a plain lock would
# deadlock there. Held only for the one-time build, never for validation.
_BUILD_LOCK = threading.RLock()


def _not_built(data: Any) -> Any:  # noqa: ARG001  # pragma: no cover
    """Stand in as a deferred schema's validator until it builds, and refuse to run.

    Never called: ``__call__`` builds before dispatching, and every site that reads
    ``_compiled`` directly forces a build first. It exists so a stray read is a loud
    error, not a silent wrong answer.
    """
    message = "internal: a deferred schema's validator was read before it built"
    raise SchemaError(message)


# The methods voluptuous calls on a ``Schema`` while building one, so a subclass
# that overrides them changes how it validates there. Probatio's compiler calls
# none of them, which ``Schema.__init_subclass__`` warns about. The list is what
# voluptuous 0.16.0 was observed to call across scalar, mapping, sequence, set,
# ``Object``, and nested schemas; ``__voluptuous_compile__`` it calls on a nested
# schema node.
_VOLUPTUOUS_COMPILE_HOOKS = frozenset(
    {
        "_compile",
        "_compile_dict",
        "_compile_list",
        "_compile_mapping",
        "_compile_object",
        "_compile_sequence",
        "_compile_set",
        "_compile_tuple",
        "__voluptuous_compile__",
    }
)

# "no key in the base schema matched", for the merge in ``extend``. A private
# object rather than ``UNDEFINED``, which is public and can itself be a mapping key:
# a base schema keyed on it would read as unmatched and keep the key the extension
# meant to replace.
_NO_MATCH = object()


def _key_literal(key: Any) -> Any:
    """Return the bare key under a (possibly nested) marker chain.

    ``Required("a")``, ``Remove("a")`` and ``Optional(Secret("a"))`` all describe
    the same key, ``"a"``. Merging schemas matches on that literal rather than on
    the marker objects, because marker hashing does not line them up:
    ``Remove`` hashes by identity, so a dict lookup keyed by one never finds
    another marker for the same key.

    This deliberately does not go through ``resolve_key``: merging must not reject
    a contradictory chain that the schema it came from has not built yet.
    """
    while isinstance(key, Marker):
        key = key.schema
    return key


def _literal_index(keys: dict[Any, Any]) -> dict[Any, Any]:
    """Index a mapping schema's keys by the literal underneath their markers.

    A key whose literal is unhashable is left out. ``Remove`` hashes by identity,
    so it can legally wrap a key schema that is not itself hashable (a callable
    validator whose class defines ``__eq__``, say); indexing it would raise, and
    the index is the wrong place to fail, since the merge may not touch that key at
    all. Nothing is lost: matching an extension key means hashing its literal too,
    so an unhashable one could never have matched. It just survives the merge.
    """
    index: dict[Any, Any] = {}
    for key in keys:
        try:
            index[_key_literal(key)] = key
        except TypeError:
            continue
    return index


class Schema(_GenericToCheckers[ResultT_co]):
    """A compiled, callable schema.

    Build it from a type, a literal, a callable, or a nested ``Schema``, then
    call it with a value to validate that value.

    It is generic in what a call returns, ``Any`` unless you say otherwise.
    ``Schema[Config](...)`` types the call as returning a ``Config``. Nothing checks
    that promise against the definition, much like ``cast``; ``DataclassSchema``
    and ``TypedDictSchema`` are the ones that derive it from a type.
    """

    # The active validator, one per state of the machine drawn at the top of this
    # module: ``_not_built``, the interpreted engine, ``_bootstrap``, the AUTO
    # counter, or the generated validator (all callables of a value). Declared so
    # every assignment site checks against the one type.
    _compiled: CompiledSchema
    # The interpreted engine, parked here only while the schema is ARMED; absent
    # from the instance dict in every other state, which is how ARMED is told apart.
    _interpreted: CompiledSchema
    # The keys a ``Secret`` marks anywhere in the declaration, found on the first
    # failed validation (``None`` until then); see ``_mark_secret_keys``.
    _secret_keys: frozenset[Any] | None = None

    def __class_getitem__(cls, item: Any) -> GenericAlias:
        """Subscribe at runtime the way ``list[int]`` does, with no ``Generic`` base.

        ``Schema[Config]`` is a ``types.GenericAlias``: calling it builds a plain
        Schema, and subclassing it subclasses Schema. Type checkers read the
        ``Generic[ResultT_co]`` base instead, so this never changes what they infer.

        A subclass declared with type parameters, like ``DataclassSchema[T]``, does
        have ``Generic`` further down its MRO. It gets ``Generic``'s subscription,
        so ``DataclassSchema[A, B]`` still raises and its parameters substitute.
        """
        generic_subscribe = getattr(super(), "__class_getitem__", None)
        if generic_subscribe is not None:
            return generic_subscribe(item)  # type: ignore[no-any-return]

        return GenericAlias(cls, item)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Warn when the subclass overrides a voluptuous compile hook Probatio never calls.

        Code written for voluptuous sometimes customizes a schema by overriding
        one of its private compile methods. Probatio has its own compiler and
        cannot honor the override, so such a subclass validates as a plain
        ``Schema``; this says so where the class is defined instead of staying
        silent. Only the class's own dictionary is read (through ``type``'s
        descriptor, so a metaclass runs nothing), so a subclass of a warned class
        does not warn again.
        """
        super().__init_subclass__(**kwargs)

        overridden = _VOLUPTUOUS_COMPILE_HOOKS.intersection(NAMESPACE_OF.__get__(cls))
        for hook in sorted(overridden):
            name = QUALNAME_OF.__get__(cls)
            message = (
                f"{VOLUPTUOUS_HOOK_WARNING} {name}.{hook}, so {name} validates as "
                "a plain Schema; write a callable validator, or define "
                "__probatio_validate__ on a type, instead"
            )
            warnings.warn(message, UserWarning, skip_file_prefixes=(PACKAGE_DIR,))

    def __init__(
        self,
        schema: Any,
        required: bool = False,  # noqa: FBT001, FBT002
        extra: int | Callable[[Any], int] = PREVENT_EXTRA,
        *,
        compile: bool | None = None,  # noqa: A002 - the public, re.compile-style name
    ) -> None:
        """Compile ``schema``; ``required`` and ``extra`` govern mapping keys.

        ``required`` and ``extra`` are positional to match voluptuous, so
        ``Schema({...}, True, ALLOW_EXTRA)`` keeps working. Besides the three
        constants, ``extra`` may be a callable that decides per unknown key: it is
        called with each key no schema key took and returns the constant to apply
        to that one key, or raises ``Invalid`` to reject it with its own error.

        ``compile`` opts this schema into a specialized, faster validator: ``True``
        always, ``False`` never, ``None`` (the default) defers to the process-wide
        :func:`set_compile_policy`. With pure validators and default factories, compiled and interpreted
        schemas return the same value and raise the same error; a validator with side
        effects can run twice when the generated code bails, and runs in schema order
        rather than input order ("Life of a validation" in the docs walks through
        both). Generation is lazy: with ``compile=True`` a schema builds its
        specialized validator on first use, under the default ``AUTO`` policy once it
        has been called enough to be worth it. :meth:`compile` builds it now on a
        schema that has not validated yet; on one already counting under ``AUTO`` it
        leaves the counter to reach its threshold. Any shape the generator does not
        handle stays on the interpreted engine.
        """
        self.schema = schema
        self.required = required
        self.extra = extra_policy(extra)
        # ``None`` defers to the policy, resolved lazily in ``_should_compile`` so a
        # policy set after this schema was built (at import time) still applies.
        self._compile_requested = compile
        # Whether ``Self`` appears anywhere in the definition. This is discovered
        # during the compile walk below (set on the first ``Self`` reached, and on
        # a combinator/wrapper branch that holds one), so the tree is walked once,
        # not a second time by a standalone pre-pass. Only a recursive schema then
        # records an active root when validated, a contextvar that is not free, so
        # a non-recursive schema, the common case, skips that cost entirely.
        self._uses_self = False
        self._built = False
        # Under the LAZY build policy a top-level user schema defers its compile walk
        # to first validation, so one that is built but never validated (an unused
        # service, trigger, or websocket schema registered at startup) never pays to
        # build and never holds its validator tree. The default stays EAGER, so the
        # drop-in promise holds: a malformed schema still raises where it is defined.
        # A combinator branch (``_INTERNAL_BUILD``) or an explicit ``compile=``
        # request builds now, since its compiled form is read at once. The schemas
        # the dataclass and TypedDict builders make may defer, and are forced to
        # build by the builder before it reads them.
        if (
            compile is None
            and not _INTERNAL_BUILD.get()
            and get_build_policy() is BuildPolicy.LAZY
        ):
            # Deferred: ``__call__`` builds on first validation, and the sites that
            # read the compiled form directly force a build first. ``_compiled`` is a
            # sentinel until then, so a stray read fails loudly instead of silently.
            self._compiled = _not_built
            if type(self) is not Schema:
                # A subclass may reassign ``schema``, ``required`` or ``extra`` once
                # this returns. ESPHome's does: it builds from a prepared dict and
                # then puts the declared form back on ``schema`` for introspection.
                # An eager build has already compiled the attributes as they stood
                # right here, so a deferred one keeps them to compile later, and a
                # reassignment changes nothing either way. These are references,
                # not copies: an in-place edit to the declaration before the first
                # validation still shows, as for a plain Schema. Read back through
                # the attributes, not the arguments: a subclass may normalize them
                # through a property or ``__setattr__``.
                # A plain Schema builds from its live attributes instead (the
                # lazy-building guide documents that window), so it keeps nothing.
                self._deferred_declaration = (self.schema, self.required, self.extra)
        else:
            self._build()

    def _build(self) -> None:
        """Compile the declaration into the validator engine.

        Split from ``__init__`` so the LAZY policy can defer it to first use. Marks
        ``self`` the root while compiling, so a ``Self`` inside resolves here; tokens
        nest, so a nested Schema restores the outer root on exit. The walk lives in
        ``_compile`` as free functions; a small context carries the policies it reads
        and reports back whether a ``Self`` was seen.
        """
        schema, required, extra = self._build_declaration()
        ctx = CompileCtx(extra, required)
        token = _COMPILING_ROOT.set(self)
        try:
            self._compiled = compile_node(schema, ctx)
        finally:
            _COMPILING_ROOT.reset(token)
        # Released only once the walk succeeded: a malformed declaration raises
        # again from the same arguments on the next call, and a built schema keeps
        # no second reference to its declaration alive.
        self.__dict__.pop("_deferred_declaration", None)
        self._uses_self = ctx.uses_self
        self._built = True
        self._arm_compile()

    def _build_declaration(self) -> tuple[Any, bool, ExtraPolicy]:
        """Return the ``schema``, ``required`` and ``extra`` a build compiles.

        A deferred subclass compiles what it held once ``Schema.__init__`` assigned
        it; everything else compiles its live attributes. See ``__init__`` for why.
        The compile walk asks too, to tell a bare ``Schema(Self)`` from a ``Self``
        inside a mapping.
        """
        # Not ``dict.get`` with a default: that reads the live attributes even when
        # a saved declaration exists, and a subclass may have made them unreadable.
        if "_deferred_declaration" in self.__dict__:
            declaration: tuple[Any, bool, ExtraPolicy] = self.__dict__[
                "_deferred_declaration"
            ]
            return declaration

        return (self.schema, self.required, self.extra)

    def _ensure_built(self) -> None:
        """Force a lazily-deferred schema to build now; a no-op once built.

        Called wherever the compiled form is needed directly (a nested schema being
        compiled into a parent, ``compile()``), so laziness never leaks a half-built
        schema. The lock serializes concurrent first-touches, like the compile
        bootstrap; the double check keeps the built steady state lock-free.
        """
        if not self._built:
            with _BUILD_LOCK:
                # The re-check's false edge (another thread built it between the
                # lock-free check and the lock) is reachable only under contention.
                if not self._built:  # pragma: no branch
                    self._build()

    def __call__(self, data: Any, *, context: Any = _INHERIT_CONTEXT) -> ResultT_co:
        """Validate ``data``, returning the result or raising ``MultipleInvalid``.

        ``context`` is made available to validators that read ``current_context()``
        for the duration of the call. Omitting it inherits the enclosing call's
        context (if any); passing one (including an explicit ``None``) sets it for
        this call and any nested schema that does not pass its own. So
        ``schema(data, context=None)`` clears an inherited context, where omitting
        it keeps it.
        """
        # A deferred (LAZY) schema builds here, before anything reads ``_uses_self``
        # or ``_compiled``, so the two stay consistent even when several threads race
        # the first validation (the build is serialized by ``_BUILD_LOCK``). Under the
        # default EAGER policy ``_built`` is already true, so this is one attribute
        # read and costs nothing on the validation hot path.
        if not self._built:
            self._ensure_built()

        # The engine is untyped, so each return below hands back ``Any`` as the
        # promised ``ResultT_co``. Ignored rather than routed through a typed local:
        # this is the hot path, and the promise is unchecked by design anyway.
        if context is not _INHERIT_CONTEXT:
            return self._call_with_context(data, context)  # type: ignore[no-any-return]

        # The body is inlined here (no helper call) so recursive ``Self`` and
        # ``$ref`` validation keeps the same stack-frame budget the depth guard is
        # tuned against; an extra frame per level would trip RecursionError early.
        if self._uses_self:
            return self._call_recursive(data)  # type: ignore[no-any-return]

        try:
            return self._compiled(data)  # type: ignore[no-any-return]
        except MultipleInvalid as exc:
            self._mark_secret_keys(exc)
            raise
        except Invalid as exc:
            self._mark_secret_keys(exc)
            error = exc
        # Raised outside the except block so the single error is reported on its
        # own, not chained as "during handling of the above exception".
        try:
            raise MultipleInvalid([error])
        finally:
            # Drop the error so this frame does not form a cycle (see ``Invalid``).
            del error

    def __str__(self) -> str:
        """Render as the wrapped schema, matching voluptuous.

        Callers ``str()`` a Schema to inspect the shape it wraps. Home Assistant's
        config classifier reads a leading ``{`` or ``[`` to tell dict- from
        list-based config, so this delegates to the inner schema rather than
        returning the default object repr.
        """
        return str(self.schema)

    def __repr__(self) -> str:
        """Render as voluptuous does: the inner schema, extra policy, and required."""
        return (
            f"<Schema({self.schema}, extra={_extra_name(self.extra)}, "
            f"required={self.required}) object at 0x{id(self):x}>"
        )

    def _should_compile(self) -> bool:
        """Resolve, lazily, whether this schema should use a compiled validator.

        The per-schema ``compile`` flag wins when set; an unset flag (``None``)
        falls back to the process-wide policy. Read on first use rather than at
        construction, so a policy set after this schema was built still applies.
        """
        if self._compile_requested is not None:
            return self._compile_requested
        # ON compiles on first use; AUTO compiles once the schema proves hot; OFF
        # never. Both ON and AUTO mean "set up to compile", so both arm.
        return get_compile_policy() is not CompilePolicy.OFF

    def compile(self) -> TypingSelf:
        """Eagerly opt this schema into a compiled validator, and return ``self``.

        The explicit twin of ``compile=True``, spelled to mirror ``re.compile``. It
        wins over a ``compile=False`` flag, because calling it is a more explicit
        request than the construction-time default. Unlike the flag, it generates
        now rather than on first use, whatever state the schema is in: built,
        armed, or already counting calls under ``AUTO``. A schema shape the
        generator does not handle stays interpreted (and identical); only the
        speedup is lost.
        """
        self._compile_requested = True
        # A lazily-deferred schema must build before it can be compiled from.
        self._ensure_built()

        validator = self._interpreted_validator()
        # A counting schema finishes through its counter, so a combinator that
        # captured the counter follows the swap. Only the counter is a function
        # with this attribute, so nothing user-supplied is asked for it.
        compile_now = (
            validator.__dict__.get("compile_now")
            if isinstance(validator, FunctionType)
            else None
        )
        if compile_now is not None:
            compile_now()
        else:
            self._install_validator(self._generate_from(validator))
        return self

    def _interpreted_validator(self) -> CompiledSchema:
        """Return the interpreted engine, wherever the current state keeps it.

        An ARMED schema parks it in ``_interpreted`` (``_compiled`` is the
        bootstrap); a BUILT or INTERPRETED one runs it as ``_compiled``. Past
        ARMED this is whatever ``_compiled`` holds: the generated validator, which
        callers treat as "not an engine to build from", or the AUTO counter, which
        ``compile()`` finishes through its ``compile_now`` instead. Read at compile
        time only, never per validation.
        """
        validator: CompiledSchema = self.__dict__.get("_interpreted", self._compiled)
        return validator

    def _nesting_engine(self) -> CompiledSchema:
        """Return the interpreted engine for a schema that holds this one.

        Unlike ``_interpreted_validator``, this finds the engine in every state:
        once the schema counts calls or runs generated code, the engine it
        replaced is kept for this. A schema holding this one calls the engine, or
        generates it along with itself, and never calls the validator this schema
        runs now: that one reruns its own engine on a failure, and a rerun at every
        level of a chain is twice the work per level.
        """
        engine: CompiledSchema | None = self.__dict__.get("_engine")
        return self._interpreted_validator() if engine is None else engine

    def _replace_interpreted(self, engine: CompiledSchema) -> None:
        """Swap in ``engine`` as the interpreted engine, wherever it is kept.

        The one write another module makes: the dataclass schema replaces its
        ``All`` tower with a fused validate-and-construct engine. Only valid
        while the schema is still being built (BUILT, INTERPRETED, or ARMED,
        before any call): an ARMED schema then generates from, and bails to,
        the new engine.
        """
        if "_interpreted" in self.__dict__:
            self._interpreted = engine
        else:
            self._compiled = engine

    def _install_validator(self, validator: CompiledSchema) -> None:
        """Make ``validator`` the active one, leaving ARMED (or COUNTING) for good.

        The order is the invariant: ``_compiled`` is stored *before*
        ``_interpreted`` is dropped. A combinator holding the armed bootstrap
        reads "``_interpreted`` gone" as "``_compiled`` is final", so the
        reverse order would hand it the bootstrap itself.
        """
        # The engine this replaces stays reachable for a schema that holds this one
        # (see ``_nesting_engine``). Only a mapping or sequence engine is kept: it
        # is the only kind a parent builds on.
        previous = self.__dict__.get("_interpreted", self._compiled)
        if previous is not validator and isinstance(
            previous, (_MappingValidator, _SequenceValidator)
        ):
            self._engine = previous

        self._compiled = validator
        self.__dict__.pop("_interpreted", None)

    def _arm_compile(self) -> None:
        """Set up first-use compilation when this schema is eligible.

        Eligibility is decided now from the flag and the current policy. Under the
        default (``AUTO``, no flag) a mapping or sequence schema arms, and its first
        call installs the call counter rather than generating anything. An eligible
        schema swaps its validator for a one-shot bootstrap that resolves on the
        first call, keeping construction cheap: no code generation at import.
        """
        if not self._should_compile() or not self._compilable():
            # ``compile=False`` or the off policy arms nothing and pays nothing. A
            # literal, type, callable, or ``Self``-recursive schema never generates,
            # so arming it would only add a bootstrap a combinator could capture.
            return

        self._interpreted = self._compiled
        self._compiled = self._bootstrap

    def _compilable(self) -> bool:
        """Report whether this schema is a shape the generator can compile."""
        return not self._uses_self and isinstance(
            self._compiled, (_MappingValidator, _SequenceValidator)
        )

    def _bootstrap(self, data: Any) -> Any:
        """Resolve compilation on the first call, then validate ``data``.

        Reads the policy here (so one set after construction still applies) and
        installs the right validator: the generated one now for the flag or the ON
        policy, an adaptive counter for AUTO, or the interpreted one if the policy
        turned off since arming. A combinator may have captured this bootstrap as a
        branch before the swap; every later call through that stale reference lands
        here forever, so the resolved case must stay cheap: it is a lock-free
        membership test and a delegation, not a lock acquisition per call.

        The lock-free check is sound because of the resolver's write order: the
        final validator is stored in ``_compiled`` *before* ``_interpreted`` is
        deleted (both under ``_BOOTSTRAP_LOCK``), so "``_interpreted`` gone" always
        means "``_compiled`` is final". Two threads racing a cold schema still
        resolve it once: the loser blocks on the lock, finds ``_interpreted``
        gone, and delegates. The lock covers only the swap, not the validation
        call after it.
        """
        # A direct dict check, not an accessor: a combinator that captured this
        # bootstrap calls it on every validation for as long as it lives.
        if "_interpreted" not in self.__dict__:
            return self._compiled(data)

        with _BOOTSTRAP_LOCK:
            interpreted = self.__dict__.get("_interpreted")
            # ``None`` only when another thread resolved the schema between the
            # lock-free check above and taking the lock, so the false edge is
            # reachable only under contention (the race test hits it by chance).
            if interpreted is not None:  # pragma: no branch
                flag = self._compile_requested
                if flag is None and get_compile_policy() is CompilePolicy.AUTO:
                    self._install_validator(self._auto_counter(interpreted))
                elif self._should_compile():
                    self._install_validator(self._generate_from(interpreted))
                else:
                    self._install_validator(interpreted)

        return self._compiled(data)

    def _auto_counter(self, interpreted: CompiledSchema) -> CompiledSchema:
        """Return a validator that counts calls and compiles once the schema is hot.

        Below the threshold it validates interpreted, paying only a counter; at the
        threshold it generates once and installs the compiled validator. A one-shot
        schema never reaches the threshold, so it is never compiled. A combinator
        that captured this counter keeps delegating through it to the compiled
        validator after the swap.

        The counter is not synchronized, on purpose: a lock per call would cost
        more than compiling saves. So the threshold is a level to reach, not a
        value to hit. Another thread can add to the count between this call's
        increment and its test, and a test for the exact value would then never be
        true again, leaving the schema interpreted for good. Reaching the level
        twice at once only compiles twice, to the same result.

        ``compile()`` does not wait for the threshold: it finishes the count now
        through the counter's ``compile_now`` attribute, the same step the
        threshold takes. So a combinator that captured the counter delegates to
        the generated validator afterwards, and the threshold never generates a
        second time.

        The counter keeps the validator it currently runs in a variable of its
        own and never looks itself up. A closure that named itself would be a
        reference cycle: replaced by the compiled validator, it would stay behind
        for the cyclic collector, once for every schema that compiles.
        ``compile_now`` hangs off the counter but never refers back to it, so it
        adds no cycle either.
        """
        calls = 0
        current = interpreted

        def compile_now() -> None:
            """Generate the compiled validator and make every path run it."""
            nonlocal calls, current
            # Counted out first, so a call arriving while the generation runs
            # does not start a second one.
            calls = _AUTO_COMPILE_THRESHOLD
            # Assigned only once the generation is done. Code generation is not
            # quick, and a caller that arrives while it runs keeps validating
            # interpreted.
            current = self._generate_from(interpreted)
            self._install_validator(current)

        def validate(data: Any) -> Any:
            nonlocal calls
            # Past the threshold there is nothing left to count: a combinator
            # that captured this counter keeps calling it for as long as it lives.
            if calls < _AUTO_COMPILE_THRESHOLD:
                calls += 1
                if calls >= _AUTO_COMPILE_THRESHOLD:
                    compile_now()

            return current(data)

        # Through ``__dict__``, as ``compile()`` reads it: a function attribute
        # the type checkers cannot see on a ``def``.
        validate.__dict__["compile_now"] = compile_now
        return validate

    def _generate_from(self, interpreted: CompiledSchema) -> CompiledSchema:
        """Return ``_compile_from(interpreted)``, or ``interpreted`` if it runs dry.

        Code generation recurses through every schema it generates along, a few
        frames per level, so a deep enough tree can exhaust the stack while it is
        generated, where validating it interpreted does not. Generating is an
        optimization: it must never turn a schema that validates into one that
        raises, so a schema too deep to generate stays interpreted.
        """
        try:
            return self._compile_from(interpreted)
        except RecursionError:
            return interpreted

    def _compile_from(self, interpreted: CompiledSchema) -> CompiledSchema:
        """Return a generated validator built from ``interpreted``, or it unchanged.

        A non-recursive simple mapping or single-element list schema is generatable
        here; any other shape keeps its interpreted validator. ``DataclassSchema``
        overrides this to fuse the construction step in.
        """
        if self._uses_self:
            return interpreted

        if isinstance(interpreted, _MappingValidator):
            generated = compile_mapping(interpreted)
        elif isinstance(interpreted, _SequenceValidator):
            generated = compile_sequence(interpreted)
        else:
            return interpreted

        return generated if generated is not None else interpreted

    def _mark_secret_keys(self, error: Invalid) -> None:
        """Stamp this schema's ``Secret`` keys on the errors of a failed validation.

        An error raised on a container that holds a secret key (a cross-field
        check in an ``All``, say) is not under that key, so the mapping engine
        does not scrub it, and ``humanize_error`` prints the container. The
        stamped keys tell it which values in there to mask. They are found on the
        first failure, not at build time, so a schema that never fails never
        walks its declaration for them.
        """
        keys = self._secret_keys
        if keys is None:
            keys = self._secret_keys = secret_keys(self.schema, self.extra)
        if not keys:
            return

        # Every error is stamped, at every level: a validator may raise a
        # collection that holds another, and ``humanize_error`` prints the leaves.
        # Each once: a validator's collection may hold the same error twice, or
        # itself, and following every path through it would not end.
        #
        # ``whole`` travels with an error: it sits under a secret key, as told
        # by the path of an error raised from it, so what it quotes is redacted
        # whole. An error first met without it is read again when it comes
        # back with it.
        pending: list[tuple[Invalid, bool]] = [(error, False)]
        stamped: dict[int, bool] = {}
        joined: list[Invalid] = []
        while pending:
            each, whole = pending.pop()
            seen = stamped.get(id(each))
            if seen is not None and (seen or not whole):
                continue
            stamped[id(each)] = whole

            # A schema nested in this one stamped its own keys already; this
            # walk found those too, so the union only ever adds.
            each._secret_keys = keys | each._secret_keys  # noqa: SLF001
            if isinstance(each, MultipleInvalid):
                # Its own path is that of its first error, and says nothing
                # of the others.
                pending.extend((member, whole) for member in each.errors)
            else:
                whole = whole or raised_under_a_secret_key(each, keys)
                mask_quoted_input(each, keys, whole=whole)

            # ``All`` with a ``msg`` raises its own error from the one that
            # failed, which a traceback prints along with it. Either of the two
            # may be the one that carries the path.
            pending.extend(
                (chained, whole)
                for chained in (each.__cause__, each.__context__)
                if isinstance(chained, Invalid)
            )

            # The branch errors ``SomeOf`` kept are masked like any other. Its
            # message is joined from theirs again once all of them are.
            if each._joined is not None:  # noqa: SLF001
                joined.append(each)
                pending.extend((branch, whole) for branch in each._joined)  # noqa: SLF001

        join_again(joined)

    def _call_with_context(self, data: Any, context: Any) -> Any:
        """Set the call context, then validate through the common path.

        Only the rare context-bearing call enters here, so the extra frame it adds
        never lands on the recursive hot path (where the context is already set and
        the common branch runs).
        """
        token = _VALIDATION_CONTEXT.set(context)
        try:
            return self(data)
        finally:
            _VALIDATION_CONTEXT.reset(token)

    def _call_recursive(self, data: Any) -> Any:
        """Validate while recording ``self`` as the active root.

        A ``Self`` deferred from inside a combinator resolves to this (the
        enclosing) schema, so the root must be live for the duration of the call.
        Only taken by schemas that contain ``Self``.
        """
        token = _ACTIVE_ROOT.set(self)
        try:
            return self._compiled(data)
        except MultipleInvalid as exc:
            self._mark_secret_keys(exc)
            raise
        except Invalid as exc:
            self._mark_secret_keys(exc)
            error = exc
        finally:
            _ACTIVE_ROOT.reset(token)

        try:
            raise MultipleInvalid([error])
        finally:
            del error

    def __eq__(self, other: object) -> bool:
        """Two schemas are equal when their definitions match (voluptuous semantics).

        Only the schema definition is compared, like voluptuous, so dict key order
        does not matter and a marker compares equal to its bare key. Anything that
        is not a ``Schema`` is unequal.
        """
        return isinstance(other, Schema) and other.schema == self.schema

    def __ne__(self, other: object) -> bool:
        """Inverse of equality."""
        return not self.__eq__(other)

    # Defining __eq__ drops the inherited __hash__, matching voluptuous: a Schema
    # is compared by content, not used as a dict key or set member.
    __hash__ = None  # type: ignore[assignment]

    @classmethod
    def infer(cls, data: Any, **kwargs: Any) -> TypingSelf:
        """Build a Schema from concrete example data (an API response, say).

        Each value becomes its type: a scalar maps to ``type(value)``, a non-empty
        dict to a mapping of inferred types, a non-empty list to a list of its
        items' inferred types, and an empty dict or list to the bare ``dict`` or
        ``list``. Only basic inference is supported. Keyword arguments
        (``required``, ``extra``) pass through to ``Schema``.
        """
        return cls(cls._infer_type(data), **kwargs)

    @staticmethod
    def _infer_type(value: Any) -> Any:
        """Map a concrete value to a schema node, recursing into dicts and lists."""
        if isinstance(value, dict):
            if not value:
                return dict
            return {key: Schema._infer_type(item) for key, item in value.items()}
        if isinstance(value, list):
            if not value:
                return list
            return [Schema._infer_type(item) for item in value]
        return type(value)

    def extend(
        self,
        schema: Schemable,
        required: bool | None = None,  # noqa: FBT001
        extra: int | Callable[[Any], int] | None = None,
    ) -> TypingSelf:
        """Return a new Schema with ``schema``'s keys merged into this mapping.

        Keys are matched by the bare key underneath any marker, and a key in
        ``schema`` replaces the matching one here (marker and value both), so a
        bare key can override a ``Required`` one and a ``Remove`` overrides both.
        ``required`` and ``extra`` override this schema's settings, or inherit them
        when omitted.

        ``schema`` may be a plain mapping or another ``Schema`` (voluptuous PR
        #538). Extending with a ``Schema`` carries its ``required`` intent across
        the merge: a bare key is pinned ``Required`` when the extension was built
        with ``required=True``, or kept ``Optional`` when only the result is
        required, recursively into nested mappings, so the merge does not silently
        change it. The extension's ``extra`` must match the resulting schema's;
        pass its ``.schema`` dict instead for a raw merge that ignores that.
        """
        if not isinstance(self.schema, dict):
            message = "extend is only valid on a mapping schema"
            raise SchemaError(message)

        result_required = self.required if required is None else required
        result_extra = self.extra if extra is None else extra_policy(extra)

        if isinstance(schema, Schema):
            if not same_extra_policy(schema.extra, result_extra):
                message = (
                    "extend cannot preserve the extension Schema's extra when it "
                    "differs from the resulting Schema's extra; pass its .schema "
                    "dict explicitly for a raw merge"
                )
                raise SchemaError(message)
            schema = self._normalize_schema_extension(
                schema.schema,
                schema_required=schema.required,
                result_required=result_required,
            )
        if not isinstance(schema, dict):
            message = "extend expects a mapping schema"
            raise SchemaError(message)

        # Rebuild as the same class, so extending a Schema subclass returns that
        # subclass (voluptuous PR, parity with ``type(self)``). The merge itself
        # only moves dictionary entries; the result is compiled once, here.
        return type(self)(
            _merge_mappings(self.schema, schema),
            required=result_required,
            extra=result_extra,
        )

    @staticmethod
    def _normalize_schema_extension(
        schema: Any,
        *,
        schema_required: bool,
        result_required: bool,
    ) -> Any:
        """Pin an extension Schema's required intent before its keys are merged.

        A bare key carries the extension Schema's ``required`` setting, which is
        lost once the keys are merged and recompiled under the resulting schema's
        setting. So a bare key becomes ``Required`` when the extension required it,
        or ``Optional`` when only the result is required; nested mappings are
        normalized the same way. Explicit markers and ``Extra`` pass through.
        """
        if not isinstance(schema, dict):
            return schema

        result: dict[Any, Any] = {}
        for key, value in schema.items():
            normalized_key = key
            if key is not Extra and not isinstance(key, Marker):
                if schema_required:
                    normalized_key = Required(key)
                elif result_required:
                    normalized_key = Optional(key)
            result[normalized_key] = Schema._normalize_schema_extension(
                value,
                schema_required=schema_required,
                result_required=result_required,
            )

        return result


def _merge_mappings(base: dict[Any, Any], extension: dict[Any, Any]) -> dict[Any, Any]:
    """Return ``base`` with ``extension``'s keys merged in, for ``Schema.extend``.

    A key in ``extension`` replaces the matching one in ``base``, marker and value
    both. Where both values are mappings they merge the same way, so an extension
    touching one nested key keeps the base's other nested keys (voluptuous
    semantics).
    """
    merged = dict(base)
    # Match on the bare key underneath every marker, so an extension key
    # replaces the existing one whatever marker either side wears: a bare key
    # overrides a ``Required`` one, and a ``Remove`` overrides both. Popping by
    # the key object instead would rely on marker hashing, which ``Remove``
    # breaks by hashing on identity: the pop misses and the shadowed key stays
    # in the merged schema, neither removed nor optional (issue #352).
    existing_keys = _literal_index(merged)

    for key, value in extension.items():
        try:
            # Consumed from the map as well as from ``merged``, so a second
            # extension key for the same literal adds rather than pops twice.
            existing_key = existing_keys.pop(_key_literal(key), _NO_MATCH)
        except TypeError:
            # An unhashable literal is not in the index, so nothing matches
            # there. The marker around it is still hashable (``Remove`` hashes
            # by identity), so fall back to the key object: an extension that
            # reuses the very same marker addresses the entry it already keys,
            # and a nested mapping under it still merges rather than replaces.
            existing_key = key if key in merged else _NO_MATCH
        existing = (
            merged.pop(existing_key) if existing_key is not _NO_MATCH else _NO_MATCH
        )

        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _merge_mappings(existing, value)
        else:
            merged[key] = value

    return merged


def compile_schema(
    schema: Any,
    required: bool = False,  # noqa: FBT001, FBT002
    extra: ExtraPolicy = PREVENT_EXTRA,
) -> CompiledSchema:
    """Compile a schemable into its raw validating callable.

    The compiler service the combinators use to compile their sub-schemas without
    reaching into a ``Schema``'s internals. It returns the callable that raises
    ``Invalid`` on failure; it does not wrap a lone error in ``MultipleInvalid``
    (that is ``Schema.__call__``'s job, which the structural validators compose).

    ``required`` propagates into mapping sub-schemas, the way voluptuous applies a
    combinator's ``required`` to the schemas it wraps. ``extra`` is the enclosing
    schema's extra-key policy, propagated into dict schemas nested in the
    combinator (also matching voluptuous); it defaults to ``PREVENT_EXTRA``, so a
    combinator built on its own keeps the strict default.
    """
    if schema is not Self and not isinstance(schema, _STRUCTURED_BRANCHES):
        # A leaf: a type, a literal, or a callable. Building a ``Schema`` around
        # it would compile this same node and then be thrown away. Nothing in
        # that compile reads what the ``Schema`` sets up: the deferral flag is
        # for a ``Self``, the root for a mapping or a sequence that holds one,
        # and a leaf is never armed for code generation.
        return compile_node(schema, CompileCtx(extra, required))

    # Flag the compile so a ``Self`` wrapped here (``Any(Self, ...)``) is deferred
    # to validation time rather than rejected as a bare ``Schema(Self)`` would be.
    # ``_INTERNAL_BUILD`` forces the branch eager under the LAZY policy: the
    # combinator reads its ``_compiled`` here and now, so it cannot be deferred.
    token = _COMPILING_FOR_COMBINATOR.set(True)
    internal = _INTERNAL_BUILD.set(True)
    try:
        return Schema(schema, required=required, extra=extra)._compiled  # noqa: SLF001
    finally:
        _COMPILING_FOR_COMBINATOR.reset(token)
        _INTERNAL_BUILD.reset(internal)


# The branches of a combinator that need a ``Schema`` built around them to compile:
# a mapping or a sequence can hold a ``Self`` and can be armed for code generation,
# and a ``Schema`` brings its own policies. Everything else is a leaf.
_STRUCTURED_BRANCHES = (dict, list, tuple, set, frozenset, Schema)

# Register ``Schema`` with the compile walk, which lives in ``_compile`` and needs
# the class for one ``isinstance`` check (a nested ``Schema`` reused as a value).
# Set here, after the class exists, so ``_compile`` never imports this module and
# the two stay free of an import cycle. Ready before any schema is built.
_compile_module._SCHEMA_CLS = Schema  # noqa: SLF001
