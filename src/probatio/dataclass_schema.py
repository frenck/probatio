"""Build a ``Schema`` from a dataclass or a TypedDict, driven by its annotations.

``create_dataclass_schema`` (and the ``DataclassSchema`` class around it) reads a
dataclass's fields and turns each annotation into a validator: a field validates
a plain dict, and a passing dict is turned into a dataclass instance. Fields with
a ``default`` or ``default_factory`` become ``Optional`` keys; the rest are
``Required``. ``additional_constraints`` layer extra validators onto chosen
fields with ``All``.

``create_typeddict_schema`` (and ``TypedDictSchema``) does the same for a
TypedDict, sharing the annotation mapping below. The difference is the output: a
TypedDict is a plain dict at runtime, so the validated mapping is returned as-is
(typed as the TypedDict), with nothing constructed.

This is a carry-forward of voluptuous PR #533 (issue #409), with a deliberately
richer type mapping: a parameterized generic keeps its element types
(``list[str]`` becomes ``[str]``, ``dict[str, int]`` becomes ``{str: int}``), a
nested dataclass recurses into its own schema, and ``X | None`` becomes
``Maybe(X)``. voluptuous's draft collapses a generic to its bare origin; probatio
validates all the way down. The names match the upstream draft so code written
against it keeps working if it lands.

A field annotation may also carry its own validators inline with
``Annotated[X, validator, ...]``: each callable in the metadata is applied through
``All`` in order (non-callable metadata is left for other tools). When ``X`` is a plain
type, its ``isinstance`` check runs on the *result*, so the type says what the field is
rather than gating the raw input: ``Annotated[datetime, AsDatetime()]`` parses the
string and confirms the result is a ``datetime``, keeping the field honestly typed. When
``X`` itself coerces (a nested schema), it runs first and the metadata layers on top. A
``NewType`` is followed to the type it wraps. Both are
an alternative to the ``additional_constraints`` side mapping, with the constraint
living next to the field it guards.

A PEP 695 type alias, a ``TypeVar``, ``Final[X]``, and ``ReadOnly[X]`` are unwrapped
to what they stand for. A generic dataclass or TypedDict used with its arguments
(``Box[int]``) is built with them filled into its fields. A TypedDict from
``typing_extensions`` is recognized when that module is in use, PEP 728's
``closed`` and ``extra_items`` included. An annotation that would validate nothing
(``typing.Self``, ``Iterable[int]`` whose elements would go unchecked, ``type[X]``,
a ``NamedTuple``) is refused with a ``SchemaError`` naming the field, when the
schema is built.
"""

from __future__ import annotations

import dataclasses
import enum
import functools
import inspect
import sys
import types
import typing
from collections import ChainMap, Counter, OrderedDict, defaultdict, deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Collection,
    Container,
    Generator,
    ItemsView,
    Iterable,
    Iterator,
    KeysView,
    Mapping,
    MappingView,
    MutableMapping,
    MutableSequence,
    MutableSet,
    Reversible,
    Sequence,
    ValuesView,
)
from collections.abc import Set as AbstractSet
from typing import (
    TYPE_CHECKING,
    Annotated,
    Final,
    ForwardRef,
    Literal,
    LiteralString,
    Never,
    NewType,
    NoReturn,
    NotRequired,
    Self,
    TypeAliasType,
    TypeGuard,
    TypeVar,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)
from typing import Any as TypingAny
from typing import Required as RequiredHint
from typing import Union as TypingUnion

from probatio._codegen import compile_mapping, define_function
from probatio._compile import invalid_from_value_error, recursion_guard
from probatio._engine import _MappingValidator
from probatio.error import Invalid, MultipleInvalid, SchemaError
from probatio.fields import Key
from probatio.markers import (
    UNDEFINED,
    Alias,
    Exclusive,
    Forbidden,
    Inclusive,
    Optional,
    Remove,
    Required,
    Secret,
    resolve_key,
)
from probatio.schema import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    CompiledSchema,
    Schema,
)
from probatio.validators import All, Any, Coerce, ExactSequence, In, Map, Maybe, Union

if TYPE_CHECKING:
    from probatio._engine import ExtraPolicy
    from probatio._protocols import SelfValidateHook

__all__ = [
    "DataclassSchema",
    "TypedDictSchema",
    "create_dataclass_schema",
    "create_typeddict_schema",
    "is_dataclass",
]

# One recursive-dataclass level runs the full validate-and-construct machinery
# (roughly four times the stack frames of a bare ``Self``), so each level counts
# more against the shared recursion budget, letting the guard fire before the real
# stack overflows.
_RECURSION_COST = 4


def _policy(extra: ExtraPolicy | None) -> ExtraPolicy:
    """Resolve the extra-key policy, where None means nobody chose one.

    The translator threads ``None`` down for "not chosen", so a TypedDict's own
    PEP 728 declaration (``closed``, ``extra_items``) can tell the default, which it
    overrides, from a policy someone passed, which overrides it. Not chosen and not
    declared is ``PREVENT_EXTRA``.
    """
    return PREVENT_EXTRA if extra is None else extra


class _RecursiveSchemaRef:
    """A deferred reference to a dataclass schema still under construction.

    A self-referential (or mutually recursive) dataclass field, or a recursive type
    alias, cannot name its own schema while that schema is being built, so the
    field validates through this placeholder, bound to the finished schema once it
    exists. Each call is depth-guarded, so cyclic or pathologically deep data fails
    with a clean ``Invalid`` rather than overflowing the stack, exactly like
    ``Self``.
    """

    __slots__ = ("_validate", "on_cycle", "used")

    def __init__(self) -> None:
        """Start unbound; ``bind`` fills in the compiled schema before any call."""
        self._validate: CompiledSchema | None = None
        # Set once a field takes this reference, or one to an ancestor through
        # it: the schema it stands for is on a recursion cycle. See ``_mark_cycle``.
        self.on_cycle = False
        # Set when a recursive type alias actually refers back to itself, so an
        # alias that does not recurse never pays for a bound schema.
        self.used = False

    def bind(self, schema: Schema) -> None:
        """Point the reference at the finished schema's compiled engine."""
        schema._ensure_built()  # noqa: SLF001 - force a lazily-deferred inner to build
        self._validate = schema._compiled  # noqa: SLF001

    def __call__(self, data: TypingAny) -> TypingAny:
        """Validate ``data`` against the bound schema, depth-guarded."""
        validate = self._validate
        if validate is None:  # pragma: no cover - bound before any validation runs
            message = "recursive dataclass reference used before it was bound"
            raise SchemaError(message)
        with recursion_guard(cost=_RECURSION_COST):
            return validate(data)


def is_dataclass(obj: TypingAny) -> bool:
    """Return whether ``obj`` is a dataclass type or instance.

    Thin wrapper over ``dataclasses.is_dataclass``, exposed under the probatio
    namespace so callers do not have to reach for the standard library too.
    """
    return dataclasses.is_dataclass(obj)


def _is_dataclass_type(annotation: TypingAny) -> bool:
    """Return whether an annotation is a dataclass *type* (not an instance)."""
    return isinstance(annotation, type) and dataclasses.is_dataclass(annotation)


def _base_asserts_the_result(base_schema: TypingAny) -> bool:
    """Whether an ``Annotated`` base only *checks* the value (so it runs last).

    A plain type compiles to an ``isinstance`` assertion about what the field is, so it
    runs on the metadata's result. An ``Enum`` class and a type carrying a
    ``__probatio_validate__`` protocol (ADR-007) are bare types too, but they *coerce* a
    raw value into the validated form when compiled, so they are producers and run first
    (like a nested schema or a container).

    A ``Maybe`` (from ``X | None``) or a union (from ``X | Y``) asserts when every
    branch does: it only checks that the raw value is ``None`` or one of the member
    types. So a coercer in the metadata runs first and the ``Maybe``/union confirms
    the result, extending the plain-type rule (see the module docstring) from a bare
    type to a nullable or union base (``Annotated[int | None, Coerce(...)]``). A
    ``Maybe``/union that wraps a producer (a nested dataclass, a container) is itself
    a producer and keeps running first, unless the metadata itself coerces (see
    ``_metadata_coerces``).
    """
    if isinstance(base_schema, type):
        if issubclass(base_schema, enum.Enum):
            return False

        validate: SelfValidateHook | None = getattr(
            base_schema, "__probatio_validate__", None
        )
        return not callable(validate)
    if isinstance(base_schema, Maybe):
        return _base_asserts_the_result(base_schema.validator)
    if isinstance(base_schema, (Any, Union)):
        return all(
            _base_asserts_the_result(member) for member in base_schema.validators
        )
    return False


def _metadata_coerces(item: TypingAny) -> bool:
    """Whether an ``Annotated`` metadata item *coerces* (so it should run first).

    A plain type base runs its metadata first and then confirms the result:
    ``Annotated[int, Coerce(int)]`` coerces, then the ``int`` asserts. A *producing*
    base (an ``Enum``, a nested schema, a container) normally runs first instead, so a
    constraint layers on top of the produced value. That leaves no way to preprocess a
    raw value before a producing base coerces it, which is the enum-sentinel case:
    ``Map`` a `"N.v.t."` sentinel to ``None`` before the enum sees it.

    So the same rule extends the other way: if the metadata itself carries a coercer, it
    runs first and the base confirms, even when the base produces. Only the coercion
    markers (``Coerce`` and ``Map``, and a ``Maybe``/union wrapping one, so
    ``Maybe(Coerce(...))`` counts) flip the order. An asserting constraint like ``In`` or
    a bare callable does not: it cannot be told apart from a plain check, so it keeps the
    old base-first order and sees the produced value.
    """
    if isinstance(item, (Coerce, Map)):
        return True
    if isinstance(item, Maybe):
        return _metadata_coerces(item.validator)
    if isinstance(item, (Any, Union)):
        return any(_metadata_coerces(member) for member in item.validators)
    return False


# ``typing.ReadOnly`` (PEP 705) and ``typing.TypeIs`` (PEP 742) arrived in Python
# 3.13. On 3.12 no annotation can carry them, so a fresh sentinel stands in: no
# ``get_origin`` ever returns it, and the code below needs no version branch.
_READ_ONLY: TypingAny = getattr(typing, "ReadOnly", object())
_TYPE_IS: TypingAny = getattr(typing, "TypeIs", object())

# Qualifiers say how a field may be used, not what it holds, so a value validates
# as the type they wrap. Presence (``Required``/``NotRequired``) is read separately,
# by ``_typeddict_presence``.
_QUALIFIERS = (Final, _READ_ONLY, RequiredHint, NotRequired)
_QUALIFIER_NAMES = (
    ("Final", Final),
    ("ReadOnly", _READ_ONLY),
    ("Required", RequiredHint),
    ("NotRequired", NotRequired),
)


def _typing_extensions() -> TypingAny:
    """Return the ``typing_extensions`` module if something imported it, else None.

    probatio does not depend on it. A class or form can only come from it once it
    is imported, so looking it up in ``sys.modules`` is enough, and never imports
    it on anyone's behalf.
    """
    return sys.modules.get("typing_extensions")


@functools.cache
def _qualifier_table(extensions: TypingAny) -> dict[TypingAny, TypingAny]:
    """Map each qualifier form in use to the ``typing`` qualifier it stands for.

    ``typing_extensions`` re-exports the ``typing`` qualifiers where the running
    Python has them, and ships its own where it does not (``ReadOnly`` before
    3.13). Its own one means the same thing, so it maps onto the ``typing`` one,
    which is what presence and the translator compare against. Keyed by the module,
    so the table is built once, not on every annotation.
    """
    table = {qualifier: qualifier for qualifier in _QUALIFIERS}
    for name, qualifier in _QUALIFIER_NAMES:
        table.setdefault(getattr(extensions, name, qualifier), qualifier)
    return table


def _qualifier_of(annotation: TypingAny) -> TypingAny:
    """Return the qualifier wrapping ``annotation`` (``Final[X]``, ...), or None."""
    return _qualifier_table(_typing_extensions()).get(get_origin(annotation))


def _is_typeddict(annotation: TypingAny) -> bool:
    """Whether ``annotation`` is a TypedDict class, from ``typing`` or its backport.

    ``typing_extensions`` has a TypedDict class of its own (it carries PEP 728's
    ``closed`` and ``extra_items`` ahead of the standard library), which
    ``typing.is_typeddict`` does not recognize.
    """
    if is_typeddict(annotation):
        return True

    extensions = _typing_extensions()
    return extensions is not None and bool(extensions.is_typeddict(annotation))


# Parameterized containers whose element types a schema cannot check: an iterator or
# generator is consumed by looking inside it, and the rest have no validator of their
# own. Checking only the container type would quietly drop the element types, so
# these are refused, pointing at the list (or dict) form that does validate.
_ELEMENT_CONTAINERS = frozenset(
    {
        AsyncGenerator,
        AsyncIterable,
        AsyncIterator,
        Collection,
        Container,
        Generator,
        Iterable,
        Iterator,
        KeysView,
        MappingView,
        Reversible,
        ValuesView,
        deque,
    }
)
_MAPPING_CONTAINERS = frozenset(
    {ChainMap, Counter, ItemsView, OrderedDict, defaultdict}
)


class _UnsupportedAnnotationError(SchemaError):
    """An annotation the translator refuses, raised before the field is known.

    ``_annotation_to_schema`` only sees the annotation, so it raises this with the
    offending piece (which may sit deep inside the field's full annotation). The
    caller that knows the field or parameter catches it and raises a plain
    ``SchemaError`` naming both.
    """

    def __init__(self, annotation: TypingAny, reason: str) -> None:
        """Remember the offending annotation and say why it cannot be validated."""
        self.annotation = annotation
        super().__init__(f"{_annotation_text(annotation)} {reason}")


class _NotATypeError(_UnsupportedAnnotationError):
    """The annotation is not a type or typing form at all (a validator, a value).

    Split out so the decorator can tell this common mistake apart and point at the
    places a validator belongs.
    """


def _annotation_text(annotation: TypingAny) -> str:
    """Render an annotation the way it is written: ``int``, not ``<class 'int'>``."""
    if isinstance(annotation, type):
        return annotation.__qualname__
    return repr(annotation)


def _refuse(annotation: TypingAny) -> _UnsupportedAnnotationError:
    """Explain why an annotation that is neither a type nor a known form is refused."""
    if annotation is Self:
        reason = (
            "cannot be validated: there is no class here to resolve it against. "
            "Name the class instead (a string forward reference works)."
        )
    elif annotation in (Never, NoReturn):
        reason = "cannot be validated: no value satisfies it."
    elif annotation is Final:
        reason = "carries no type to validate. Spell the type out, like Final[int]."
    elif isinstance(annotation, ForwardRef):
        reason = "is a forward reference that cannot be resolved here."
    elif get_origin(annotation) is not None or type(annotation).__module__ in (
        "typing",
        "typing_extensions",
    ):
        reason = "cannot be validated: it does not describe a value."
    else:
        return _NotATypeError(
            annotation,
            "is not a type, so it cannot be validated. An annotation must be a "
            "type; put a validator in Annotated[type, validator].",
        )
    return _UnsupportedAnnotationError(annotation, reason)


def _refuse_container(
    annotation: TypingAny, origin: TypingAny, args: tuple[TypingAny, ...]
) -> _UnsupportedAnnotationError:
    """Refuse a container whose element types would go unchecked, naming the fix."""
    if origin is type:
        return _UnsupportedAnnotationError(
            annotation,
            "cannot be validated: a class is not checked against type[...]. Annotate "
            "it as type, with a validator in Annotated[type, validator] if needed.",
        )
    if origin in _MAPPING_CONTAINERS:
        key = _annotation_text(args[0])
        value = _annotation_text(args[1]) if len(args) > 1 else "int"
        suggestion = f"dict[{key}, {value}]"
    else:
        suggestion = f"list[{_annotation_text(args[0])}]"
    return _UnsupportedAnnotationError(
        annotation,
        "cannot be validated: only the container type would be checked, not what "
        f"it holds. Annotate it as {suggestion} instead.",
    )


def _is_named_tuple(annotation: type) -> bool:
    """Whether a class is a ``NamedTuple`` (a tuple subclass with named fields)."""
    return issubclass(annotation, tuple) and hasattr(annotation, "_fields")


def _refuse_named_tuple(annotation: TypingAny) -> _UnsupportedAnnotationError:
    """Refuse a NamedTuple, bare or generic: its fields would go unchecked.

    An ``isinstance`` check would pass any instance, whatever its fields hold, and a
    NamedTuple has no mapping form to validate field by field.
    """
    return _UnsupportedAnnotationError(
        annotation,
        "cannot be validated: a NamedTuple's fields are not checked. Use a "
        "dataclass, or a tuple[...] of its field types.",
    )


# How many uses of one type alias may be expanding at once. Same-specialization
# recursion (``type Tree = list[Tree] | int``) never stacks, it hits the deferred
# reference on the first repeat. An alias that grows its own argument on every step
# (``type Nest[T] = T | list[Nest[list[T]]]``) never repeats a specialization, so
# without a cap it would expand until the interpreter's recursion limit. Nesting a
# real alias eight deep by hand (``Pair[Pair[...]]``) is well past any sane schema.
_ALIAS_EXPANSION_LIMIT = 8

# How many type aliases, of any kind, may be expanding at once. Distinct aliases
# each resolve, so the per-alias cap above never stops a long chain of them, but
# every layer costs Python stack frames: a chain a thousand aliases deep would
# overflow the stack mid-build. No real program nests 64 distinct aliases inside
# one another, so past that the annotation is refused rather than crashed on.
_ALIAS_DEPTH_LIMIT = 64


class _ByIdentity:
    """Key an unhashable alias argument by the object itself, never by its repr.

    Two different objects can share a repr (two function-local aliases both named
    ``Alias``), so a repr key could mistake one alias use for another. Identity is
    exact, and holding the object keeps its id from being reused.
    """

    __slots__ = ("target",)

    def __init__(self, target: TypingAny) -> None:
        """Wrap ``target``, compared and hashed by identity."""
        self.target = target

    def __eq__(self, other: object) -> bool:
        """Equal only to a wrapper around the very same object."""
        return isinstance(other, _ByIdentity) and other.target is self.target

    def __hash__(self) -> int:
        """Hash by the wrapped object's identity."""
        return id(self.target)


def _is_alias_use(annotation: TypingAny) -> bool:
    """Whether ``annotation`` is a PEP 695 type alias, bare or with arguments."""
    return isinstance(annotation, TypeAliasType) or isinstance(
        get_origin(annotation), TypeAliasType
    )


def _alias_of(annotation: TypingAny) -> TypeAliasType:
    """Return the ``TypeAliasType`` behind an alias use (``Pair`` for ``Pair[int]``)."""
    if isinstance(annotation, TypeAliasType):
        return annotation
    return cast("TypeAliasType", get_origin(annotation))


def _argument_key(argument: TypingAny) -> TypingAny:
    """Key one alias argument: by equality when it hashes, by identity when not."""
    try:
        hash(argument)
    except TypeError:
        return _ByIdentity(argument)
    return argument


def _alias_key(annotation: TypingAny) -> tuple[TypeAliasType, tuple[TypingAny, ...]]:
    """Key a type alias use for recursion tracking: the alias plus its arguments.

    The alias object itself is part of the key, so two distinct aliases never share
    one, whatever their names. ``Pair[Annotated[int, []]]`` has an unhashable
    argument (its metadata is a list), which is keyed by identity instead.
    """
    return (
        _alias_of(annotation),
        tuple(_argument_key(argument) for argument in get_args(annotation)),
    )


def _parameter_default(param: TypingAny) -> TypingAny:
    """Return a type parameter's PEP 696 default, or the parameter itself if none.

    Defaults arrived in Python 3.13; on 3.12 there is no ``has_default``, so every
    parameter comes back as itself. Like an alias value, a default is evaluated
    lazily, so reading one can raise ``NameError``.
    """
    has_default = getattr(param, "has_default", None)
    return param.__default__ if has_default is not None and has_default() else param


def _substitute(form: TypingAny, substitution: dict[TypingAny, TypingAny]) -> TypingAny:
    """Fill the type parameters of ``form`` in from ``substitution``, by identity."""
    if isinstance(form, TypeVar):
        return substitution.get(form, form)

    # A bare generic class (``type Boxes = Box``) has free parameters of its own,
    # but subscripting it with them would hide its dataclass or TypedDict routing.
    free = () if isinstance(form, type) else getattr(form, "__parameters__", ())
    if not free:
        return form
    return form[tuple(substitution.get(param, param) for param in free)]


def _alias_value(annotation: TypingAny) -> TypingAny:
    """Return what a type alias stands for, with a generic alias's arguments filled in.

    ``Pair[int]`` for ``type Pair[T] = tuple[T, T]`` becomes ``tuple[int, int]``. The
    substitution goes by parameter name, not position, since the value may use the
    parameters in a different order than the alias declares them.
    """
    alias = _alias_of(annotation)
    try:
        substitution = _bind_parameters(
            annotation,
            alias.__type_params__,
            get_args(annotation) if alias is not annotation else None,
            "the alias's",
        )
        value = alias.__value__
    except NameError as exc:
        # An alias value and a parameter default are both evaluated lazily, on
        # first access, so an undefined name in either only surfaces here.
        raise _UnsupportedAnnotationError(
            annotation,
            f"cannot be validated: its value or a type parameter default does not "
            f"resolve ({exc}).",
        ) from exc

    return _substitute(value, substitution)


def _bind_parameters(
    annotation: TypingAny,
    params: tuple[TypingAny, ...],
    given: tuple[TypingAny, ...] | None,
    owner: str,
) -> dict[TypingAny, TypingAny]:
    """Pair a generic's type parameters with the arguments it was given.

    Shared by a generic type alias (``Pair[int]``) and a generic class
    (``Box[int]``). ``given`` is None for a bare use, where a parameter without a
    default stays unbound, the way a type checker reads it (a bound still applies).
    A parameter left out of an applied use takes its PEP 696 default; without one,
    the arguments do not match and the annotation is refused. ``owner`` names whose
    parameters they are, for that message. A default is evaluated lazily, so reading
    one can raise ``NameError``; the caller turns that into a refusal.
    """
    applied = given is not None
    given = given or ()
    mismatch = _UnsupportedAnnotationError(
        annotation,
        f"cannot be validated: its arguments do not match {owner} type parameters.",
    )
    if applied and (
        len(given) > len(params)
        or not all(isinstance(param, TypeVar) for param in params)
    ):
        raise mismatch

    substitution: dict[TypingAny, TypingAny] = {}

    # Parameters fill in left to right, so a default may name an earlier
    # parameter: ``type Pair[T = int, U = T]`` used bare is ``tuple[int, int]``.
    for position, param in enumerate(params):
        # A given argument can be the parameter itself: the body of
        # ``type Tree[T] = list[Tree[T]] | T`` passes ``T`` back in.
        explicit = position < len(given)
        argument = (
            given[position]
            if explicit
            else _substitute(_parameter_default(param), substitution)
        )
        if explicit or argument is not param:
            substitution[param] = argument
        elif applied:
            # Applied, a parameter without a default is a missing argument.
            # Used bare, it stays unbound, the way a type checker reads a bare
            # generic (a bound still applies).
            raise mismatch

    return substitution


def _alias_parts(
    annotation: TypingAny,
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> tuple[TypingAny, list[TypingAny]]:
    """Translate a PEP 695 type alias (``type Positive = int``) into its parts.

    Returns the same ``(base schema, metadata validators)`` pair as
    ``_annotated_parts``, so an alias of an ``Annotated`` type joins any metadata
    around it exactly as if it were written inline: ``Annotated[Trimmed, len]`` for
    ``type Trimmed = Annotated[str, str.strip]`` is ``Annotated[str, str.strip,
    len]``, final type check included.

    A generic alias used with arguments (``Pair[int]``) has them substituted first.
    A recursive alias (``type Tree = list[Tree] | int``) refers back to itself
    through a deferred reference, the same mechanism a recursive dataclass uses: the
    build terminates, and the reference is bound to the finished alias (its own
    metadata included, nothing from outside it), so deep or cyclic data fails
    cleanly instead of overflowing the stack. An alias that does not recurse costs
    nothing extra; its value is translated in place.

    An alias whose recursion changes its own argument at every step never meets
    itself again, so the number of uses of one alias expanding at once is capped
    (``_ALIAS_EXPANSION_LIMIT``) and such an alias is refused.
    """
    key = _alias_key(annotation)
    if key in self_refs:
        ref = self_refs[key]
        ref.used = True
        return ref, []

    _guard_alias_growth(annotation, key, self_refs)
    ref = _RecursiveSchemaRef()
    base_schema, extras = _annotated_parts(
        _alias_value(annotation), {**self_refs, key: ref}, extra
    )
    if base_schema is ref:
        # ``type Loop = Loop``, or ``type W = Annotated[W, f]``: there is no type
        # under the wrappers at all, only the alias again.
        raise _refuse_self_alias(annotation)

    if ref.used:
        ref.bind(Schema(_combine(base_schema, extras), extra=_policy(extra)))
    return base_schema, extras


def _guard_alias_growth(
    annotation: TypingAny,
    key: TypingAny,
    keys: Iterable[TypingAny],
    kind: str = "type alias",
) -> None:
    """Refuse an alias that expands too deep to be translated.

    ``keys`` are the alias keys already being expanded around this use. Once
    ``_ALIAS_EXPANSION_LIMIT`` uses of the same alias are expanding, it keeps growing
    its own arguments and never ends. Once ``_ALIAS_DEPTH_LIMIT`` aliases of any kind
    are expanding, the chain is deeper than the stack can follow. A generic class
    use (``Node[int]``) is keyed the same way and guarded by the same limits;
    ``kind`` names which of the two grew.
    """
    alias = key[0]
    # A class use is in ``keys`` once per extra-keys policy it is built under;
    # counted once, so only a use that keeps changing its arguments grows.
    uses = {other.use if isinstance(other, _PolicyKey) else other for other in keys}
    expanding = [other for other in uses if isinstance(other, tuple)]
    if sum(1 for other in expanding if other[0] is alias) >= _ALIAS_EXPANSION_LIMIT:
        raise _UnsupportedAnnotationError(
            annotation,
            f"cannot be validated: the {kind} expands without end, its "
            "recursion never repeats the same arguments.",
        )
    if len(expanding) >= _ALIAS_DEPTH_LIMIT:
        raise _UnsupportedAnnotationError(
            annotation,
            f"cannot be validated: it nests more than {_ALIAS_DEPTH_LIMIT} type "
            "aliases deep.",
        )


def _refuse_self_alias(annotation: TypingAny) -> _UnsupportedAnnotationError:
    """Refuse an alias that, under its wrappers, only names itself again."""
    return _UnsupportedAnnotationError(
        annotation, "cannot be validated: the type alias only refers to itself."
    )


def _dataclass_class(annotation: TypingAny) -> type | None:
    """Return the dataclass ``annotation`` names (``Box`` for ``Box[int]``), or None."""
    cls = get_origin(annotation) or annotation
    return cls if _is_dataclass_type(cls) else None


def _typeddict_class(annotation: TypingAny) -> type | None:
    """Return the TypedDict ``annotation`` names (``Page`` for ``Page[int]``), or None."""
    cls = get_origin(annotation) or annotation
    return cls if _is_typeddict(cls) else None


def _class_key(annotation: TypingAny, cls: type) -> TypingAny:
    """Key a dataclass or TypedDict use for recursion tracking.

    A use is keyed by the class and what its type parameters are bound to, PEP 696
    defaults included, so two uses that bind the same share a key and two that
    bind differently never do: ``Node[int]`` and ``Node[str]`` build schemas of
    their own, a bare ``Node[T = int]`` is ``Node[int]``, and ``Node[int]`` met
    again inside itself refers back. A use that binds nothing (``Node`` without
    defaults, or ``Node[T]`` over its own parameters) is the bare class.
    """
    params = getattr(cls, "__parameters__", ())
    bound = _class_substitution(annotation, cls)
    effective = tuple(bound.get(param, param) for param in params)
    if effective == params:
        return cls
    return (cls, tuple(_argument_key(argument) for argument in effective))


@dataclasses.dataclass(frozen=True, slots=True, eq=False)
class _PolicyKey:
    """Key a dataclass or TypedDict schema being built by its use and extra policy.

    A field's ``Key(extra=...)`` builds the class it names under another policy, so
    ``Node`` met again under its own policy refers back to the schema being built,
    while under a different one it builds a schema of its own (at most one per
    policy, so recursion still ends).

    A callable policy is told apart by identity, not by its own ``==`` and hash:
    it need not be hashable, and the same object is the same policy.
    """

    use: TypingAny
    extra: ExtraPolicy | None

    def _policy_identity(self) -> object:
        """Return what tells this policy apart: the constant, or the callable's id."""
        return ("callable", id(self.extra)) if callable(self.extra) else self.extra

    def __eq__(self, other: object) -> bool:
        """Equal when the use matches and the policy is the same one."""
        return (
            isinstance(other, _PolicyKey)
            and self.use == other.use
            and self._policy_identity() == other._policy_identity()
        )

    def __hash__(self) -> int:
        """Hash the use with the policy's identity."""
        return hash((self.use, self._policy_identity()))


def _class_substitution(
    annotation: TypingAny, cls: type, scope: type | None = None
) -> dict[TypingAny, TypingAny]:
    """Bind a generic class's own type parameters for one use of it.

    ``Box[int]`` binds ``T`` to ``int``. A bare ``Box`` leaves ``T`` unbound (its
    bound still applies) unless ``T`` has a PEP 696 default, the same reading a
    bare generic alias gets.

    A quoted argument (``Box["int"]``) is resolved first, in ``scope``: the class
    whose bases the use was written in, or else ``cls`` itself, since the caller's
    namespace is unknown. One that does not resolve there is kept as it is, and
    refused once a field needs it.
    """
    given = None
    if annotation is not cls:
        given = tuple(
            _resolve_argument(argument, scope or cls)
            for argument in get_args(annotation)
        )

    try:
        return _bind_parameters(
            annotation, getattr(cls, "__parameters__", ()), given, "the class's"
        )
    except NameError as exc:  # pragma: >=3.13 cover - defaults are PEP 696, 3.13+
        raise _UnsupportedAnnotationError(
            annotation,
            f"cannot be validated: a type parameter default does not resolve ({exc}).",
        ) from exc


def _resolve_argument(argument: TypingAny, scope: type) -> TypingAny:
    """Resolve a quoted type argument in ``scope``, or keep it when it cannot be.

    The quote may sit anywhere inside the argument (``Box[list["int"]]``);
    ``get_type_hints`` evaluates nested forward references along with the rest.
    """
    if not _has_forward_reference(argument):
        return argument

    try:
        return _resolve_in_class(scope, argument)
    except _UnsupportedAnnotationError:
        return argument


def _has_forward_reference(argument: TypingAny) -> bool:
    """Whether a quoted type sits in ``argument``, at any depth."""
    if isinstance(argument, (str, ForwardRef)):
        return True
    return any(_has_forward_reference(inner) for inner in get_args(argument))


def _generic_bases(
    cls: type, substitution: dict[TypingAny, TypingAny]
) -> Iterator[tuple[type, dict[TypingAny, TypingAny]]]:
    """Yield each dataclass or TypedDict base of ``cls`` with its parameters bound.

    ``substitution`` binds the parameters of ``cls``, and flows into the arguments
    a base is given: ``class Sub[U](Base[list[U]])`` used as ``Sub[int]`` yields
    ``Base`` with its ``T`` bound to ``list[int]``. Only these bases declare fields;
    ``Generic[T]`` and ``object`` do not.
    """
    for base in types.get_original_bases(cls):
        origin = get_origin(base) or base
        if _is_dataclass_type(origin) or _is_typeddict(origin):
            own = _class_substitution(base, origin, cls)
            yield (
                origin,
                {
                    param: _substitute(argument, substitution)
                    for param, argument in own.items()
                },
            )


def _field_substitutions(
    cls: type, substitution: dict[TypingAny, TypingAny]
) -> dict[str, dict[TypingAny, TypingAny]]:
    """Map each field name to the type parameter bindings of the class declaring it.

    ``class Sub(Base[int])`` inherits ``item: T`` from ``Base``, where ``T`` means
    ``int``, so a field is filled in with the bindings its declaring class sees, not
    the ones of the class being built. Each generic base is bound through
    ``substitution`` in turn, so ``class Sub[U](Base[list[U]])`` used as
    ``Sub[int]`` reads ``item`` as ``list[int]``. The declaring class is the one
    whose annotation ``get_type_hints`` returned for the field.
    """
    bindings = _class_bindings(cls, substitution, {})

    if _is_typeddict(cls):
        # A TypedDict keeps no MRO of its bases, so a field cannot be traced to
        # the class declaring it. Its bases are all bare here (a parameterized one
        # is refused, see ``_parameterized_typeddict_base``), binding their
        # parameters by default at most, so one merged set serves every field.
        merged: dict[TypingAny, TypingAny] = {}
        for bound in bindings.values():
            for param, argument in bound.items():
                merged.setdefault(param, argument)
        return dict.fromkeys(cls.__annotations__, merged)

    # ``get_type_hints`` walks the MRO from ``object`` up, a later class replacing
    # an earlier one's annotation; walking it the same way makes each field end up
    # with the bindings of the class its hint came from.
    fields: dict[str, dict[TypingAny, TypingAny]] = {}
    for owner in reversed(cls.__mro__):
        for name in inspect.get_annotations(owner):
            fields[name] = bindings.get(owner, {})
    return fields


def _class_bindings(
    cls: type,
    substitution: dict[TypingAny, TypingAny],
    bindings: dict[type, dict[TypingAny, TypingAny]],
) -> dict[type, dict[TypingAny, TypingAny]]:
    """Collect the bound type parameters of ``cls`` and of every generic base below it.

    A class reached again through another path (a diamond) keeps the bindings it
    was first reached with, and its bases are not walked again, so a deep diamond
    hierarchy costs one visit per class.
    """
    if cls in bindings:
        return bindings

    bindings[cls] = substitution
    for origin, bound in _generic_bases(cls, substitution):
        _class_bindings(origin, bound, bindings)
    return bindings


def _parameterized_typeddict_base(cls: type, seen: set[type]) -> TypingAny:
    """Return the first parameterized generic TypedDict ``cls`` inherits, or None.

    A TypedDict erases its bases from its MRO, so which class declares an
    inherited field cannot be told reliably, and with it which binding of a
    type parameter applies. ``class Child(Base[int])`` is therefore refused, and so
    is any TypedDict inheriting from such a class. A bare generic base
    (``class Child(Base)``) is fine: its parameters stay unbound.
    """
    for base in types.get_original_bases(cls):
        origin = get_origin(base)
        if origin is not None and _is_typeddict(origin):
            return base
        if origin is None and _is_typeddict(base) and base not in seen:
            seen.add(base)
            found = _parameterized_typeddict_base(base, seen)
            if found is not None:
                return found
    return None


def _refuse_parameterized_typeddict_base(annotation: TypingAny, cls: type) -> None:
    """Refuse a TypedDict that inherits from a parameterized generic TypedDict."""
    base = _parameterized_typeddict_base(cls, set())
    if base is not None:
        raise _UnsupportedAnnotationError(
            annotation,
            f"cannot be validated: it inherits from {get_origin(base).__name__}[...], "
            "and a TypedDict inheriting from a parameterized generic TypedDict is "
            "not supported yet.",
        )


def _field_hints(
    annotation: TypingAny, cls: type, hints: dict[str, TypingAny]
) -> dict[str, TypingAny]:
    """Fill a class's type parameters into its resolved field annotations.

    ``hints`` are the class's ``get_type_hints``. For ``Box[int]`` a field typed
    ``T`` comes back as ``int``, and ``list[T]`` as ``list[int]``; an inherited
    field takes the bindings of its generic base. A class that is not generic, and
    has no generic base, comes back unchanged.
    """
    substitutions = _field_substitutions(cls, _class_substitution(annotation, cls))
    return {
        name: _substitute_field(hint, substitutions.get(name, {}))
        for name, hint in hints.items()
    }


def _substitute_field(
    hint: TypingAny, substitution: dict[TypingAny, TypingAny]
) -> TypingAny:
    """Fill type parameters into one field annotation, ``InitVar[T]`` included."""
    if not substitution:
        return hint
    if isinstance(hint, dataclasses.InitVar):
        return dataclasses.InitVar(_substitute(hint.type, substitution))
    return _substitute(hint, substitution)


def _peel_step(annotation: TypingAny) -> tuple[TypingAny, list[TypingAny]] | None:
    """Peel one wrapping layer off an annotation, or return None when there is none.

    The layers are the ones that wrap a type without changing it: ``Annotated``
    (its metadata comes back), a qualifier (``Final``, ``ReadOnly``, ``Required``,
    ``NotRequired``), and a type alias (its value). Value translation and the
    field's ``Key`` lookup both walk annotations through this one function, so
    they always agree on where metadata can sit.
    """
    origin = get_origin(annotation)
    if origin is Annotated:
        base, *meta = get_args(annotation)
        return base, meta
    if _qualifier_of(annotation) is not None:
        return get_args(annotation)[0], []
    if _is_alias_use(annotation):
        return _alias_value(annotation), []
    return None


@dataclasses.dataclass(slots=True)
class _Unwrapped:
    """An annotation with every wrapping layer peeled off (see ``_unwrap``)."""

    base: TypingAny
    metadata: list[TypingAny]
    qualifiers: list[TypingAny]
    aliases: list[TypingAny]


def _unwrap(annotation: TypingAny, *, through_annotated: bool = True) -> _Unwrapped:
    """Peel every wrapping layer off an annotation, down to the type it wraps.

    Walks ``_peel_step`` through any nesting of ``Annotated``, qualifiers, and type
    aliases, and returns the base type, all metadata (inner first and outer after,
    the order nested ``Annotated`` flattens to), the qualifiers met (outermost
    first), and the keys of the aliases expanded on the way. Everything that reads a
    field's structure apart from the value translator (its ``Key``, its presence,
    a union tag, the trusted constructor) goes through here, so they all see what
    the translator sees.

    A chain of distinct aliases always resolves fully. An alias that wraps itself
    (``type W = Annotated[W, f]``) has no type under it and is refused, as is one
    that keeps growing its own arguments; nothing is ever silently dropped.

    ``through_annotated=False`` stops at an ``Annotated``, returning it as the base.
    Union tag routing and the trusted constructor use that: metadata can coerce or
    reject, so a member or value behind it keeps its ordered validation.
    """
    metadata: list[TypingAny] = []
    qualifiers: list[TypingAny] = []
    aliases: list[TypingAny] = []
    while (layer := _peel_step(annotation)) is not None:
        if not through_annotated and get_origin(annotation) is Annotated:
            break
        if _is_alias_use(annotation):
            key = _alias_key(annotation)
            if key in aliases:
                raise _refuse_self_alias(annotation)
            _guard_alias_growth(annotation, key, aliases)
            aliases.append(key)
        elif (qualifier := _qualifier_of(annotation)) is not None:
            qualifiers.append(qualifier)
        annotation, meta = layer
        metadata = [*meta, *metadata]
    return _Unwrapped(annotation, metadata, qualifiers, aliases)


def _literal_values(
    args: tuple[TypingAny, ...], seen: frozenset[TypingAny] = frozenset()
) -> list[TypingAny]:
    """Flatten a ``Literal``'s members, expanding any member that is a type alias.

    ``Literal[Primary, "green"]`` for ``type Primary = Literal["red", "blue"]`` is
    ``Literal["red", "blue", "green"]``; Python flattens a nested ``Literal`` itself,
    but not one behind an alias (or a chain of them). An alias already being
    expanded contributes nothing
    new, so a self-referencing one ends. An alias that names anything other than a
    ``Literal`` cannot be a member. A value reached twice is kept once, compared by
    type too, so ``1`` and ``True`` stay distinct, as ``Literal`` keeps them.
    """
    values: list[TypingAny] = []
    for arg in args:
        if not _is_alias_use(arg):
            values.append(arg)
            continue

        key = _alias_key(arg)
        if key in seen:
            continue
        # ``seen`` holds the aliases expanding around this member, so one that grows
        # its arguments through Literal members (``type Grow[T] =
        # Literal[Grow[list[T]], "a"]``) is still caught.
        _guard_alias_growth(arg, key, seen)
        # Resolve the whole alias chain (``type Palette = Primary``). Python only
        # allows a Literal (or an alias of one) here, so metadata or a qualifier on
        # the way means the member is not one.
        resolved = _unwrap(arg)
        if (
            resolved.metadata
            or resolved.qualifiers
            or get_origin(resolved.base) is not Literal
        ):
            raise _UnsupportedAnnotationError(
                arg,
                "cannot be validated: a Literal member alias must name a Literal.",
            )
        values.extend(
            _literal_values(get_args(resolved.base), seen | {key, *resolved.aliases})
        )

    unique: list[TypingAny] = []
    for value in values:
        if not any(type(kept) is type(value) and kept == value for kept in unique):
            unique.append(value)
    return unique


def _typevar_to_schema(
    annotation: TypeVar,
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> TypingAny:
    """Validate a TypeVar by what it may stand for.

    A bound TypeVar validates as its bound, a constrained one as any of its
    constraints. One with neither accepts anything, and that is correct, not a
    fallback: any value is a valid ``T`` when ``T`` is unconstrained.
    """
    try:
        bound = annotation.__bound__
        constraints = annotation.__constraints__
    except NameError as exc:
        # A PEP 695 bound (``def f[T: Foo]``) is evaluated lazily, on first access.
        raise _UnsupportedAnnotationError(
            annotation, f"cannot be validated: its bound does not resolve ({exc})."
        ) from exc

    if bound is not None:
        return _annotation_to_schema(bound, self_refs, extra)
    if constraints:
        return _union_to_schema(constraints, self_refs, extra)
    return object


def _annotation_to_schema(
    annotation: TypingAny,
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> TypingAny:
    """Map a single type annotation to a probatio schema fragment.

    ``self_refs`` maps each dataclass type on the current build stack to its
    deferred reference. A field whose type is one of them (a self-referential or
    mutually recursive dataclass) becomes that reference instead of recursing
    forever, and the reference resolves once its schema is built. A type alias
    being expanded is tracked the same way.

    ``extra`` is the enclosing schema's extra-key policy, threaded into every
    nested dataclass, TypedDict, and container so the policy applies all the way
    down. A ``Key(extra=...)`` in a field's ``Annotated`` metadata overrides it for
    that field's subtree. None means nobody chose one (see ``_policy``), which lets
    a nested TypedDict's PEP 728 declaration apply.

    An annotation that cannot be validated raises ``_UnsupportedAnnotationError``
    rather than quietly accepting anything: a ``typing.Self``, a container whose
    element types would go unchecked (``Iterable[int]``, ``deque[int]``), a
    ``type[X]``, a ``NamedTuple``, or something that is not a type at all.
    """
    return _combine(*_annotated_parts(annotation, self_refs, extra))


def _annotated_parts(
    annotation: TypingAny,
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> tuple[TypingAny, list[TypingAny]]:
    """Split an annotation into its base schema and its ``Annotated`` validators.

    Every wrapping layer ``_peel_step`` knows (``Annotated``, a qualifier, a type
    alias) is looked through, and the callable metadata of all of them is gathered
    in flattened order, inner first. ``_combine`` then decides the execution order
    once, against the innermost base, so an annotation behaves the same whether its
    metadata is written inline or split across aliases and qualifiers. Non-callable
    metadata is for other tools and ignored here, except a ``Key(extra=...)``, which
    pins the extra-key policy for its subtree, overriding the inherited one.
    """
    if _is_alias_use(annotation):
        return _alias_parts(annotation, self_refs, extra)

    layer = _peel_step(annotation)
    if layer is None:
        return _type_to_schema(annotation, self_refs, extra), []

    inner, meta = layer
    key = next((item for item in meta if isinstance(item, Key)), None)
    inner_extra = key.extra if key is not None and key.extra is not None else extra
    base_schema, inner_extras = _annotated_parts(inner, self_refs, inner_extra)
    return base_schema, [*inner_extras, *(item for item in meta if callable(item))]


def _combine(base_schema: TypingAny, extras: list[TypingAny]) -> TypingAny:
    """Join a base schema and its ``Annotated`` validators in the right order."""
    if not extras:
        return base_schema
    # A plain type compiles to an ``isinstance`` check: an assertion about what the
    # field *is*, so it runs on the result, after the metadata. A coercing hint
    # (``Annotated[int, Coerce(int)]``, ``Annotated[datetime, AsDatetime()]``) then
    # produces the value the type confirms, keeping the field honestly typed. A base
    # that *produces* the value runs first, so a constraint layers on top of the
    # produced value: a nested schema, a container, and also a bare type that
    # coerces when compiled (an ``Enum`` class, or a type with a
    # ``__probatio_validate__`` protocol from ADR-007, both turn a raw value into the
    # validated form).
    #
    # The exception: if the metadata itself coerces (a ``Coerce`` or ``Map``), it runs
    # first even against a producing base, so a raw value can be reshaped before the
    # base coerces it. That is what lets ``Map`` fold an enum sentinel to ``None``
    # ahead of the enum. The base then only confirms an already-produced member.
    if _base_asserts_the_result(base_schema) or any(
        _metadata_coerces(item) for item in extras
    ):
        return All(*extras, base_schema)
    return All(base_schema, *extras)


def _type_to_schema(  # noqa: C901, PLR0911, PLR0912
    annotation: TypingAny,
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> TypingAny:
    """Map an annotation with no wrapping layer left to its schema fragment."""
    if annotation is TypingAny:
        return object
    if annotation is None or annotation is type(None):
        return None

    if hasattr(annotation, "__supertype__"):
        # A ``NewType`` is a thin alias; validate against the type it wraps.
        return _annotation_to_schema(annotation.__supertype__, self_refs, extra)

    if isinstance(annotation, TypeVar):
        return _typevar_to_schema(annotation, self_refs, extra)
    if annotation is LiteralString:
        # Whether a string is a literal is a static property; at runtime it is a str.
        return str

    # A dataclass, bare or generic (``Box[int]``), validates as its own schema. So
    # does a TypedDict: it cannot be an ``isinstance`` check, since it has no
    # runtime type of its own.
    cls = _dataclass_class(annotation) or _typeddict_class(annotation)
    if cls is not None:
        if not _is_dataclass_type(cls):
            _refuse_parameterized_typeddict_base(annotation, cls)
        key = _class_key(annotation, cls)
        reference = self_refs.get(_PolicyKey(key, extra))
        if reference is not None:
            _mark_cycle(self_refs, _PolicyKey(key, extra))
            return reference
        if isinstance(key, tuple):
            _guard_alias_growth(annotation, key, self_refs, "generic class")

        build = (
            create_dataclass_schema
            if _is_dataclass_type(cls)
            else create_typeddict_schema
        )
        return build(annotation, extra=extra, _self_refs=self_refs)

    origin = get_origin(annotation)
    args = get_args(annotation)
    if annotation is Sequence or (origin is Sequence and not args):
        # A bare ``Sequence`` is ``Sequence[Any]``; see the parameterized one below.
        return _list_or_tuple(object)

    if origin is None:
        if not isinstance(annotation, type):
            raise _refuse(annotation)
        if _is_named_tuple(annotation):
            raise _refuse_named_tuple(annotation)
        return annotation

    if origin in (TypeGuard, _TYPE_IS):
        # A narrowing function returns a plain bool.
        return bool
    if origin in (TypingUnion, types.UnionType):
        return _union_to_schema(args, self_refs, extra)
    if origin is Literal:
        values = _literal_values(args)
        if not values:
            # ``type Empty = Literal[Empty]``: an In([]) would reject everything.
            raise _UnsupportedAnnotationError(
                annotation,
                "cannot be validated: it has no values once its aliases are expanded.",
            )
        return In(values)
    if origin is tuple and not args and hasattr(annotation, "__args__"):
        # ``tuple[()]`` has empty arguments, but it is the empty tuple. A bare
        # ``typing.Tuple`` names no shape at all, and has no ``__args__``.
        return ExactSequence([])
    if (
        len(args) == 1
        and args[0] is Ellipsis
        and any(origin is container for container in _BUILTIN_CONTAINERS)
    ):
        # ``list[...]`` names the container and no item type: validate it as that.
        # ``Sequence[...]`` is left to the refusal below: as a plain ``isinstance``
        # check it would take a string.
        return origin
    if not args:
        # A bare generic alias (``typing.List``, ``typing.Dict``): no element type
        # to descend into, so validate the container type itself.
        return origin
    if origin is type or origin in _ELEMENT_CONTAINERS or origin in _MAPPING_CONTAINERS:
        raise _refuse_container(annotation, origin, args)
    if isinstance(origin, type) and _is_named_tuple(origin):
        # A generic NamedTuple (``Point[int]``) has the class as its origin, so it
        # would otherwise fall through to the same fieldless ``isinstance`` check.
        raise _refuse_named_tuple(annotation)
    _check_argument_count(annotation, origin, args)
    if origin is list:
        return [_annotation_to_schema(args[0], self_refs, extra)]
    if origin is set:
        return {_annotation_to_schema(args[0], self_refs, extra)}
    if origin is frozenset:
        return frozenset([_annotation_to_schema(args[0], self_refs, extra)])
    if origin is dict:
        return {
            _annotation_to_schema(args[0], self_refs, extra): _annotation_to_schema(
                args[1],
                self_refs,
                extra,
            ),
        }
    if origin is tuple:
        return _tuple_to_schema(args, self_refs, extra)
    if origin is Sequence:
        # A list or a tuple, kept as given, like ``tuple[X, ...]``. A str, bytes,
        # or bytearray is a Sequence too, but reading one as a sequence of
        # characters (or ints) is never what a config field means, so it is not.
        return _list_or_tuple(_annotation_to_schema(args[0], self_refs, extra))
    if origin is MutableSequence:
        # Of the two, only a list can be mutated in place.
        return [_annotation_to_schema(args[0], self_refs, extra)]
    if origin in (AbstractSet, MutableSet):
        return {_annotation_to_schema(args[0], self_refs, extra)}
    if origin in (Mapping, MutableMapping):
        return {
            _annotation_to_schema(args[0], self_refs, extra): _annotation_to_schema(
                args[1], self_refs, extra
            ),
        }
    if isinstance(origin, type):
        # Any other generic class (a ``Callable[..., T]``, a user-defined generic)
        # validates as the class: its arguments describe nothing checkable on the
        # value itself.
        return origin
    # A typing construct that is not a type (``ClassVar[int]``, ``Unpack[Ts]``).
    raise _refuse(annotation)


def _union_to_schema(
    args: tuple[TypingAny, ...],
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> TypingAny:
    """Map a union: ``X | None`` becomes ``Maybe(X)``, a wider union becomes ``Any``.

    A union of dataclasses that share a literal tag field (a ``kind: Literal[...]``
    that is distinct per member) becomes a discriminated ``Union``: the tag picks
    the one branch to validate, instead of trying every member in order. Without
    such a tag it stays an ``Any``.
    """
    has_none = type(None) in args
    member_types = [a for a in args if a is not type(None)]
    members = [_annotation_to_schema(a, self_refs, extra) for a in member_types]

    if len(members) == 1:
        inner: TypingAny = members[0]
    else:
        discriminant = _build_discriminant(member_types, members)
        inner = (
            Union(*members, discriminant=discriminant)
            if discriminant is not None
            else Any(*members)
        )

    return Maybe(inner) if has_none else inner


def _literal_tags(annotation: TypingAny) -> dict[str, TypingAny]:
    """Return the fields of a dataclass typed as a single-value ``Literal``.

    These are the candidate tag fields for a discriminated union: a field annotated
    ``Literal["circle"]`` carries one fixed value that names the variant. The hints
    resolve cleanly here, since every member's schema was built (and its hints
    resolved) before this runs. ``annotation`` may be a generic use
    (``Shape[int]``), whose arguments fill in the fields first.
    """
    tags: dict[str, TypingAny] = {}
    dataclass_type = cast("type", _dataclass_class(annotation))
    hints = _field_hints(
        annotation, dataclass_type, get_type_hints(dataclass_type, include_extras=True)
    )
    for field in _iter_init_fields(dataclass_type):
        # Only constructor fields, the ones the schema validates: an ``init=False``
        # field never comes from the input, and its alias may not even resolve.
        name = field.name
        base = _unwrap(_field_annotation(hints[name])).base
        if get_origin(base) is Literal:
            # Flattened like the field's own validator, so ``Literal[Both]`` for
            # ``type Both = Literal["a", "b"]`` is two values, not one tag.
            values = _literal_values(get_args(base))
            if len(values) == 1:
                tags[name] = values[0]

    return tags


def _build_discriminant(
    member_types: list[TypingAny], members: list[TypingAny]
) -> TypingAny:
    """Build a discriminant for a union of tagged dataclasses, or None.

    Every member must be a dataclass, and they must share a tag field whose
    single-value ``Literal`` differs across members. The returned discriminant
    reads that field from the input and selects the one matching member.
    """
    # A member may name its dataclass through an alias or a qualifier. An
    # ``Annotated`` member stays opaque: its metadata may coerce the input (even
    # rewrite the tag), so the union keeps trying the members in order.
    bases = [
        _unwrap(member_type, through_annotated=False).base
        for member_type in member_types
    ]
    if any(_dataclass_class(base) is None for base in bases):
        return None

    tag_maps = [_literal_tags(base) for base in bases]
    common = set(tag_maps[0])
    for tags in tag_maps[1:]:
        common &= set(tags)

    for field_name in sorted(common):
        values = [tags[field_name] for tags in tag_maps]
        if len(set(values)) == len(values):
            # Distinct tag values: a clean discriminator. Map each to its member.
            by_value = dict(zip(values, members, strict=True))
            return _make_discriminant(field_name, by_value)
    return None


def _make_discriminant(
    field_name: str, by_value: dict[TypingAny, TypingAny]
) -> TypingAny:
    """Return a ``Union`` discriminant selecting a member by its tag field value."""

    def discriminant(value: TypingAny, validators: list[TypingAny]) -> list[TypingAny]:
        """Pick the member whose tag matches; fall back to all on a miss."""
        if isinstance(value, Mapping):
            try:
                match = by_value.get(value.get(field_name))
            except TypeError:
                # An unhashable tag value cannot index the map; treat as no match.
                match = None
            if match is not None:
                return [match]
        return validators

    return discriminant


def _mark_cycle(
    self_refs: dict[TypingAny, _RecursiveSchemaRef], target: TypingAny
) -> None:
    """Flag every schema from ``target`` down to the current level as on a cycle.

    A recursive reference is only taken for a type still under construction, so
    the schemas built between it and the field taking the reference all lie on
    the cycle the reference closes (``self_refs`` is in build-stack order).

    A TypedDict schema reads the flag: it is a plain mapping schema that arms
    itself by policy and swaps its own engine for generated code, and a generated
    validator bails to its interpreted twin on a failure. On a cycle the twin
    re-enters that same generated code one level down, so a failing validation
    doubles once per level of data, exponential in its depth. A dataclass schema
    needs no flag: it never swaps its own engine (see ``_FusedDataclassSchema``),
    so a recursive reference to it always lands on the interpreted one.
    """
    marking = False
    for referenced_type, ref in self_refs.items():
        if referenced_type == target:
            marking = True
        if marking:
            ref.on_cycle = True


def _tuple_to_schema(
    args: tuple[TypingAny, ...],
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> TypingAny:
    """Map a tuple: ``tuple[X, ...]`` is homogeneous, ``tuple[X, Y]`` is positional.

    Both accept a list or a tuple, since a sequence arrives as a list from JSON,
    and preserve whichever was given (the value is not coerced between them).
    """
    if len(args) == 2 and args[1] is Ellipsis:
        return _list_or_tuple(_annotation_to_schema(args[0], self_refs, extra))
    return exact_positions(
        [_annotation_to_schema(a, self_refs, extra) for a in args], extra
    )


def exact_positions(positions: list[TypingAny], extra: ExtraPolicy | None) -> TypingAny:
    """Build the ``ExactSequence`` a fixed tuple is, under the policy around it.

    ``ExactSequence`` compiles each position under the strict default, the way
    voluptuous does. A ``tuple[dict[str, int]]`` under ``REMOVE_EXTRA`` means its
    mapping drops unknown keys too, so with a policy chosen each position is a
    ``Schema`` of its own that carries it.
    """
    if extra is None:
        return ExactSequence(positions)
    return ExactSequence([Schema(position, extra=extra) for position in positions])


# The built-in containers whose ``X[...]`` names the container and no item type.
# Matched by identity, like the ``Ellipsis``: ``==`` runs a metaclass's own code.
_BUILTIN_CONTAINERS = (list, set, frozenset, dict, tuple)

# How many type arguments each container takes; another count is a mistake that
# would otherwise fail on a missing argument, or quietly ignore a spare one.
_TYPE_ARGUMENT_COUNTS: dict[TypingAny, int] = {
    list: 1,
    set: 1,
    frozenset: 1,
    dict: 2,
    Sequence: 1,
    MutableSequence: 1,
    AbstractSet: 1,
    MutableSet: 1,
    Mapping: 2,
    MutableMapping: 2,
}


def _check_argument_count(
    annotation: TypingAny, origin: TypingAny, args: tuple[TypingAny, ...]
) -> None:
    """Refuse a container given the wrong number of type arguments (``dict[str]``)."""
    expected = _TYPE_ARGUMENT_COUNTS.get(origin)
    if expected is None or len(args) == expected:
        return

    plural = "s" if expected > 1 else ""
    raise _UnsupportedAnnotationError(
        annotation,
        f"cannot be validated: {origin.__name__} takes {expected} type "
        f"argument{plural}, not {len(args)}.",
    )


def _list_or_tuple(element: TypingAny) -> TypingAny:
    """Accept a list or a tuple of ``element``, returning the container it got."""
    return Any([element], (element,))


def _constant(value: TypingAny) -> TypingAny:
    """Return a zero-argument factory that yields ``value`` unchanged.

    A dataclass default is a literal, even when it happens to be a callable, so it
    is wrapped here: the marker calls a callable default to produce the value, and
    ``print`` as a field default must come back as ``print``, not its return value.
    """
    return lambda: value


def _iter_init_fields(dataclass_type: type) -> list[TypingAny]:
    """Return every constructor field of a dataclass, regular and ``InitVar``.

    ``dataclasses.fields`` drops ``InitVar`` pseudo-fields, but they are real
    constructor parameters (passed on to ``__post_init__``), so a schema that omits
    them cannot build the instance and leaks a ``TypeError``. The private
    ``_FIELD_INITVAR`` sentinel is the only reliable way to find them, since under
    ``from __future__ import annotations`` the field type is a bare string. An
    ``init=False`` field is not a constructor argument, so it is skipped. The
    private names are read through ``getattr`` so the types stay clean.
    """
    fields_map = getattr(dataclass_type, "__dataclass_fields__", {})
    regular = getattr(dataclasses, "_FIELD", object())
    initvar = getattr(dataclasses, "_FIELD_INITVAR", object())

    return [
        field
        for field in fields_map.values()
        if field.init and field._field_type in (regular, initvar)  # noqa: SLF001
    ]


def _field_annotation(hint: TypingAny) -> TypingAny:
    """Unwrap an ``InitVar[X]`` or ``Final[X]`` annotation to ``X``.

    ``Final`` only says the attribute is not reassigned; a ``Final`` field is still a
    constructor field, and its ``Annotated`` metadata (a ``Key``) must still be read.
    Other hints are left untouched.
    """
    if isinstance(hint, dataclasses.InitVar):
        return hint.type
    if get_origin(hint) is Final:
        return get_args(hint)[0]
    return hint


def _field_key_spec(annotation: TypingAny) -> Key | None:
    """Return the ``Key`` spec in a field annotation's ``Annotated`` metadata, or None.

    The metadata is gathered the same way the value is translated, through
    ``Annotated``, qualifiers, and type aliases in any nesting, so a Key inside an
    alias or under ``Final`` still applies.
    """
    specs = [item for item in _unwrap(annotation).metadata if isinstance(item, Key)]
    if len(specs) > 1:
        message = "a field carries more than one Key spec"
        raise SchemaError(message)
    return specs[0] if specs else None


def _check_facets(spec: Key, name: TypingAny) -> None:
    """Reject a ``Key`` that sets two role-defining facets at once.

    ``alias``/``forbidden``/``remove``/``inclusive``/``exclusive`` define what the
    key *is* and are mutually exclusive; ``secret`` layers on top and is exempt.
    """
    facets = [
        facet
        for facet in ("alias", "forbidden", "remove", "inclusive", "exclusive")
        if getattr(spec, facet) not in (None, False)
    ]
    if len(facets) > 1:
        message = f"field {name!r} Key sets conflicting facets: {', '.join(facets)}"
        raise SchemaError(message)


def _key_from_spec(  # noqa: PLR0913
    name: TypingAny,
    spec: Key | None,
    *,
    inferred_required: bool,
    default: TypingAny,
    has_default: bool,
    constructs: bool,
) -> TypingAny:
    """Turn a field's ``Key`` spec and inferred presence into one mapping key (ADR-013).

    ``inferred_required`` is the presence the field implies on its own (no default
    for a dataclass, ``total``/``Required`` for a TypedDict). ``default`` is the
    marker ``default=`` argument the field's own default supplies (``UNDEFINED`` when
    it has none). ``constructs`` is true for a dataclass, whose constructor needs a
    value for every field.
    """
    if spec is None:
        return Required(name) if inferred_required else Optional(name, default=default)

    _check_facets(spec, name)
    if spec.required is not None and (
        spec.forbidden or spec.remove or spec.inclusive is not None
    ):
        # ``required`` governs presence; it is meaningless for a forbidden or removed
        # field (never taken from the input) or an inclusive group (all-or-none).
        target = (
            "Forbidden"
            if spec.forbidden
            else "Remove"
            if spec.remove
            else "an inclusive group"
        )
        message = f"field {name!r}: required does not apply to {target}"
        raise SchemaError(message)
    required = spec.required if spec.required is not None else inferred_required

    if spec.forbidden:
        _guard_never_supplied(name, "Forbidden", constructs=constructs, has=has_default)
        base: TypingAny = Forbidden(name, msg=spec.msg, description=spec.description)
    elif spec.remove:
        _guard_never_supplied(name, "Remove", constructs=constructs, has=has_default)
        base = Remove(name)
    elif spec.alias is not None:
        names = (spec.alias,) if isinstance(spec.alias, str) else tuple(spec.alias)
        base = Alias(
            name,
            *names,
            accept_canonical=spec.accept_canonical,
            required=required,
            # A required alias is always supplied, so it carries no default.
            default=UNDEFINED if required else default,
            msg=spec.msg,
            description=spec.description,
        )
        _guard_absent(
            name, "Alias", constructs=constructs, present=required, has=has_default
        )
    elif spec.inclusive is not None:
        base = Inclusive(
            name,
            spec.inclusive,
            msg=spec.msg,
            default=default,
            description=spec.description,
        )
        _guard_absent(
            name, "Inclusive", constructs=constructs, present=False, has=has_default
        )
    elif spec.exclusive is not None:
        # ``required`` names the group requirement (one member present), not this
        # member's presence. A required group must not be satisfied by a default (that
        # would neutralize ``required``), so it gets none; the non-selected member then
        # takes its dataclass default at construction. An optional group keeps the
        # default, which fills (and coerces) a member when the group is empty.
        base = Exclusive(
            name,
            spec.exclusive,
            msg=spec.msg,
            description=spec.description,
            required=bool(spec.required),
            default=UNDEFINED if spec.required else default,
        )
        _guard_absent(
            name, "Exclusive", constructs=constructs, present=False, has=has_default
        )
    elif required:
        # A required field with a default is the mapping form's
        # ``Required(key, default=...)``: the key is guaranteed in the result, filled
        # from the default when the input omits it. Without a default the key must be
        # supplied, since there is nothing to fall back on.
        base = Required(
            name, default=default, msg=spec.msg, description=spec.description
        )
    else:
        base = Optional(
            name, default=default, msg=spec.msg, description=spec.description
        )
        _guard_absent(
            name, "Optional", constructs=constructs, present=False, has=has_default
        )

    if spec.secret:
        base = Secret(base, msg=spec.msg, description=spec.description)
    return base


def _check_constraint_names(
    owner: str, constraints: dict[TypingAny, TypingAny], names: Iterable[str]
) -> None:
    """Reject an ``additional_constraints`` key that names no field.

    A constraint is keyed by field name, so a name that matches nothing would
    never run. Silently dropping it hides a typo (and a dotted path like
    ``"inner.x"``, which is not a field name and is not resolved), so the schema
    is refused at build time instead.
    """
    unknown = sorted(set(constraints) - set(names), key=repr)
    if unknown:
        listed = ", ".join(repr(name) for name in unknown)
        message = f"additional_constraints for {owner!r} name no such field: {listed}"
        raise SchemaError(message)


def _guard_never_supplied(
    name: TypingAny, marker: str, *, constructs: bool, has: bool
) -> None:
    """Reject a Forbidden/Remove dataclass field with no default (never supplied)."""
    if constructs and not has:
        message = (
            f"{marker} field {name!r} needs a default, "
            "since it is never taken from the input"
        )
        raise SchemaError(message)


def _guard_absent(
    name: TypingAny, marker: str, *, constructs: bool, present: bool, has: bool
) -> None:
    """Reject a dataclass field that can be absent yet has no default to construct."""
    if constructs and not present and not has:
        message = (
            f"{marker} field {name!r} needs a default: it can be absent from the "
            "input, and the dataclass constructor needs a value"
        )
        raise SchemaError(message)


def _resolved_field_hints(annotation: TypingAny, cls: type) -> dict[str, TypingAny]:
    """Resolve a class's field annotations, with its type parameters filled in."""
    try:
        hints = get_type_hints(cls, include_extras=True)
    except Exception as exc:
        # An unresolvable forward reference (or any annotation error) is a schema
        # definition problem, reported as SchemaError rather than a leaked NameError.
        message = f"cannot resolve type hints for {cls.__name__!r}: {exc}"
        raise SchemaError(message) from exc

    return _field_hints(annotation, cls, hints)


def _field_mapping(
    annotation: TypingAny,
    dataclass_type: type,
    constraints: dict[str, TypingAny],
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> dict[TypingAny, TypingAny]:
    """Build the mapping schema for a dataclass's constructor fields.

    ``annotation`` is how the dataclass was named: ``dataclass_type`` itself, or a
    use like ``Box[int]`` whose arguments fill in the fields' type parameters.
    """
    hints = _resolved_field_hints(annotation, dataclass_type)
    fields = list(_iter_init_fields(dataclass_type))
    _check_constraint_names(
        dataclass_type.__name__, constraints, (field.name for field in fields)
    )

    mapping: dict[TypingAny, TypingAny] = {}
    for field in fields:
        annotation = _field_annotation(hints.get(field.name, TypingAny))
        try:
            value_schema = _annotation_to_schema(annotation, self_refs, extra)
        except _UnsupportedAnnotationError as exc:
            message = f"field {field.name!r} of {dataclass_type.__name__!r}: {exc}"
            raise SchemaError(message) from exc
        if field.name in constraints:
            value_schema = All(value_schema, constraints[field.name])

        if field.default is not dataclasses.MISSING:
            default: TypingAny = _constant(field.default)
            has_default = True
        elif field.default_factory is not dataclasses.MISSING:
            default = field.default_factory
            has_default = True
        else:
            default = UNDEFINED
            has_default = False

        key = _key_from_spec(
            field.name,
            _field_key_spec(annotation),
            inferred_required=not has_default,
            default=default,
            has_default=has_default,
            constructs=True,
        )
        mapping[key] = value_schema

    return mapping


def constructed_mapping(schema: Schema) -> Schema | None:
    """Return the mapping a constructing schema validates, or None for any other.

    A dataclass schema validates a mapping and then builds an instance from it, so
    its top-level node is that pair rather than the mapping itself. Tools that
    describe a schema's fields (a codec, a form renderer) want the mapping, and
    should not have to know how the pair is put together.
    """
    node = schema.schema
    if isinstance(node, All) and any(
        isinstance(validator, _Constructor) for validator in node.validators
    ):
        return cast("Schema", node.validators[0])
    return None


class _Constructor:
    """Turn a validated dict into a dataclass instance (the final ``All`` step)."""

    __slots__ = ("_filter_keys", "_init_fields", "dataclass_type")

    def __init__(
        self,
        dataclass_type: type,
        remove: frozenset[TypingAny] = frozenset(),
        *,
        filter_keys: bool = True,
    ) -> None:
        """Remember the type and which of its fields the constructor accepts.

        ``remove`` names the ``Key(remove=True)`` fields, whose value is always
        dropped, so they take their dataclass default regardless of the input (even a
        value ``ALLOW_EXTRA`` kept because it failed the field's own validation).

        ``filter_keys=False`` is the caller asserting the validated dict can only
        hold init-field keys (no ``ALLOW_EXTRA``, no ``Remove`` fields);
        ``_fuse_validate_and_construct`` reads it to splat the validated dict
        straight into the constructor, skipping both this object and its filter.
        """
        self.dataclass_type = dataclass_type
        self._filter_keys = filter_keys
        self._init_fields = (
            frozenset(field.name for field in _iter_init_fields(dataclass_type))
            - remove
        )

    def __call__(self, data: dict[TypingAny, TypingAny]) -> TypingAny:
        """Construct the dataclass, passing only the keys it accepts.

        Extra keys (kept by ``ALLOW_EXTRA``) and dropped ``Remove`` keys are left out
        here, since a dataclass cannot take an unexpected keyword argument. The
        hot paths never get here (the fused interpreted engine and the generated
        code construct directly); this runs only through the ``All`` tower kept
        for a ``Self``-using schema, where an always-on filter costs nothing that
        matters.
        """
        kwargs = {key: value for key, value in data.items() if key in self._init_fields}
        return self.dataclass_type(**kwargs)

    def __repr__(self) -> str:
        """Render with the target type, so it reads well in an ``All`` repr."""
        return f"<construct {self.dataclass_type.__name__}>"


def create_dataclass_schema(
    dataclass_type: type,
    additional_constraints: dict[str, TypingAny] | None = None,
    *,
    required: bool = False,
    extra: int | Callable[[TypingAny], int] | None = None,
    _self_refs: dict[TypingAny, _RecursiveSchemaRef] | None = None,
) -> Schema:
    """Build a ``Schema`` that validates a dict and constructs a dataclass.

    Each field's annotation becomes a validator (``list[str]`` to ``[str]``, a
    nested dataclass to its own schema, ``X | None`` to ``Maybe(X)``, and so on).
    Fields with a ``default`` or ``default_factory`` are ``Optional`` (the default
    fills in when the key is absent); fields without one are ``Required``.
    ``additional_constraints`` maps a field name to an extra validator, run after
    the type check with ``All``. The resulting schema validates a plain mapping
    and returns an instance of ``dataclass_type``. A self-referential or mutually
    recursive dataclass is supported: such a field validates against the same
    schema, depth-guarded.

    A generic dataclass may be passed with its arguments (``Box[int]``): its fields
    are then validated with the type parameters filled in, and the result is still
    a ``Box`` instance.
    """
    cls = _dataclass_class(dataclass_type)
    if cls is None:
        message = (
            f"create_dataclass_schema expects a dataclass type, got {dataclass_type!r}"
        )
        raise SchemaError(message)

    # Register the deferred reference before field schemas are built, so recursive
    # fields can point at it.
    self_refs = dict(_self_refs or {})
    ref = _RecursiveSchemaRef()
    self_refs[_PolicyKey(_class_key(dataclass_type, cls), extra)] = ref
    mapping = _field_mapping(
        dataclass_type, cls, additional_constraints or {}, self_refs, extra
    )

    # DataclassSchema compiles mapping validation and construction together, so it
    # needs an interpreted inner mapping to read from.
    inner = Schema(mapping, required=required, extra=_policy(extra), compile=False)
    # Resolve through the chain so a nested Remove (``Secret(Remove(...))``) counts too.
    remove = frozenset(
        facets.key
        for facets in map(resolve_key, mapping)
        if isinstance(facets.marker, Remove)
    )
    # Under PREVENT_EXTRA/REMOVE_EXTRA with no Remove fields (the default and the
    # overwhelmingly common case), the mapping is built exclusively from the init
    # fields, so every key surviving validation is an init-field name by
    # construction and the constructor's filter would be a per-call no-op. A
    # callable policy may keep an unknown key, so it filters like ALLOW_EXTRA.
    constructor = _Constructor(
        cls,
        remove,
        filter_keys=(
            callable(inner.extra) or inner.extra == ALLOW_EXTRA or bool(remove)
        ),
    )
    schema: _FusedDataclassSchema[TypingAny] = _FusedDataclassSchema(
        All(inner, constructor)
    )
    # Fused before ``bind``, so a recursive field's captured engine is the fused
    # one too, not the slower combinator tower.
    _install_fused_interpreted(schema)
    ref.bind(schema)

    return schema


def _fuse_validate_and_construct(
    validate_mapping: CompiledSchema, constructor: _Constructor
) -> CompiledSchema:
    """Return one closure that validates the mapping and constructs the instance.

    An input that is already an instance of the dataclass passes straight through,
    untouched. That makes an instance-valued default idiomatic (a field typed
    ``T`` with ``default_factory=T`` fills in a ``T()`` when the key is absent, and
    the default is not re-validated as a mapping), and it lets a caller hand in a
    built instance. Only a mapping is validated and constructed.

    The public schema shape stays ``Schema(All(inner, _Constructor))``; this is
    only a faster interpreted engine for it. Called generically, that ``All``
    tower is five frames of pure delegation per validation (the callable guard,
    ``All.__call__``, the inner ``Schema.__call__``, and the shim around the
    constructor) around the two calls that do real work. The closure keeps just
    those two, with the guard's ``ValueError`` normalization replicated verbatim.

    Error-shape parity: the mapping engine's errors propagate untouched (a
    ``MultipleInvalid`` passed through the tower unchanged, and its bare
    wrong-type error reaches every consumer the same way, since
    ``Schema.__call__`` wraps a lone ``Invalid`` itself and the enclosing engines
    flatten a ``MultipleInvalid`` to the same leaves). A constructor failure is
    wrapped exactly as the tower did, exception chain included: the ``ValueError``
    normalization mirrors the callable guard, and the ``MultipleInvalid`` wrap
    mirrors ``All``, so tracebacks keep reading identically.
    """
    dataclass_type = constructor.dataclass_type
    construct: Callable[..., TypingAny] = constructor

    def _constructor_error(exc: ValueError) -> MultipleInvalid:
        """Build the tower-identical error for a constructor ``ValueError``."""
        error = invalid_from_value_error(exc)
        error.__cause__ = exc
        return MultipleInvalid([error])

    if constructor._filter_keys:  # noqa: SLF001

        def validate(data: TypingAny) -> TypingAny:
            """Validate the mapping, then construct through the filter."""
            if isinstance(data, dataclass_type):
                return data
            validated = validate_mapping(data)
            try:
                return construct(validated)
            except MultipleInvalid:
                raise
            except Invalid as exc:
                raise MultipleInvalid([exc]) from exc
            except ValueError as exc:
                error = _constructor_error(exc)
                raise error from error.errors[0]

        return validate

    def validate_splat(data: TypingAny) -> TypingAny:
        """Validate the mapping, then splat it straight into the constructor."""
        if isinstance(data, dataclass_type):
            return data
        validated = validate_mapping(data)
        try:
            return dataclass_type(**validated)
        except MultipleInvalid:
            raise
        except Invalid as exc:
            raise MultipleInvalid([exc]) from exc
        except ValueError as exc:
            error = _constructor_error(exc)
            raise error from error.errors[0]

    return validate_splat


def _install_fused_interpreted(schema: _FusedDataclassSchema[TypingAny]) -> None:
    """Swap ``schema``'s interpreted engine for the fused validate-and-construct.

    ``schema`` wraps ``All(inner, _Constructor)``. The inner mapping schema is
    pinned interpreted (``compile=False``), so its engine can be captured
    directly. A ``Self``-using inner keeps the tower: its resolution runs through
    the inner ``Schema.__call__``'s active-root bookkeeping.

    The fused engine lands wherever the interpreted validator lives (see
    ``Schema._replace_interpreted``); on a schema armed for lazy compilation it
    then also becomes the generated code's bail-out fallback.
    """
    # Force a lazily-deferred wrapper to build first, so its arming and engine are
    # in place before the fused engine replaces the interpreted one.
    schema._ensure_built()  # noqa: SLF001
    inner, constructor = schema.schema.validators

    # What code generation compiles from, taken from the build, as the fused
    # engine is. ``schema`` is a public attribute a caller (or a subclass) may
    # change later, and the interpreted engine never sees that change, so neither
    # may the generated code: not the schema's own, and not its twin.
    schema._generation_source = (  # noqa: SLF001
        inner._compiled,  # noqa: SLF001
        constructor.dataclass_type,
    )

    if inner._uses_self:  # noqa: SLF001
        return
    fused = _fuse_validate_and_construct(inner._compiled, constructor)  # noqa: SLF001
    # Kept by name too: the bail-out of the generated twin.
    schema._fused_engine = fused  # noqa: SLF001
    schema._replace_interpreted(fused)  # noqa: SLF001


# Distinguishes "the fast constructor has not been built yet" from "built, and the
# shape is not handled, so it is None and we fall back to validating".
_UNSET = object()


def _mentions_dataclass(
    annotation: TypingAny, seen: frozenset[TypingAny] = frozenset()
) -> bool:
    """Whether a dataclass type appears (or may hide) anywhere in ``annotation``.

    Wrappers are looked through with ``_unwrap``, a ``NewType`` is followed to the
    type it wraps, and a TypedDict is searched through its fields, the same places
    validation goes to build a dataclass. A ``TypeVar`` may stand for a dataclass,
    so it counts. ``seen`` holds the aliases and TypedDicts already being explored,
    so a recursive one ends instead of looping.
    """
    unwrapped = _unwrap(annotation)
    if any(key in seen for key in unwrapped.aliases):
        return False
    base = unwrapped.base
    if _dataclass_class(base) is not None or isinstance(base, TypeVar):
        return True

    seen = seen | set(unwrapped.aliases)
    if isinstance(base, NewType):
        return _mentions_dataclass(base.__supertype__, seen)
    if _typeddict_mentions_dataclass(base, seen):
        return True
    return any(_mentions_dataclass(arg, seen) for arg in get_args(base))


def _typeddict_mentions_dataclass(
    annotation: TypingAny, seen: frozenset[TypingAny]
) -> bool:
    """Whether ``annotation`` is a TypedDict with a dataclass in its values.

    Validation builds a dataclass nested in a TypedDict field or in its PEP 728
    ``extra_items``, so the trusted constructor must not pass that dict through
    untouched. A TypedDict whose types do not resolve is assumed to hide one, which
    only costs a fallback.
    """
    typeddict = _typeddict_class(annotation)
    if typeddict is None or typeddict in seen:
        return False

    try:
        values = list(get_type_hints(typeddict, include_extras=True).values())
        extra_items = _declared_extra_items(typeddict, {})
    except Exception:  # noqa: BLE001 - any resolution failure means "cannot tell"
        return True
    if extra_items is not _UNDECLARED and extra_items is not _CLOSED:
        values.append(extra_items)

    seen = seen | {typeddict}
    return any(_mentions_dataclass(value, seen) for value in values)


def _may_accept_dict(annotation: TypingAny) -> bool:
    """Whether a value of ``annotation`` might be a ``dict`` at runtime.

    A single-dataclass union dispatches on ``isinstance(value, dict)``, so it is only
    safe when every other alternative is known *not* to accept a dict; anything else
    falls back to validation. Known safe: a ``Literal`` (its values are hashable,
    never a dict) and a class that is neither a ``Mapping`` nor a base of ``dict``.
    Everything else counts as accepting one: a ``dict``, a ``Mapping``, a
    ``TypedDict``, ``object``, ``Any``, a ``TypeVar``, an ``Annotated`` (its
    metadata may change the value), and any form this cannot see into.
    """
    annotation = _unwrap(annotation, through_annotated=False).base
    origin = get_origin(annotation)
    if origin is Literal:
        return False
    if annotation is TypingAny or origin is Annotated:
        # Both can be classes (``Any`` since Python 3.11, the ``Annotated`` origin
        # on 3.12), so the check below would wrongly say no.
        return True

    runtime_type = origin if origin is not None else annotation
    if not isinstance(runtime_type, type) or _is_typeddict(runtime_type):
        return True
    try:
        return issubclass(dict, runtime_type) or issubclass(runtime_type, Mapping)
    except TypeError:
        # A Protocol that is not runtime checkable cannot answer; assume it might.
        return True


def _union_expr(
    annotation: TypingAny,
    var: str,
    namespace: dict[str, TypingAny],
    building: frozenset[TypingAny],
    tag: str,
) -> str | None:
    """Build a value from a ``Union`` (including ``Optional``), or ``None``.

    Handles three shapes: a union with no dataclass in it (``int | str``), whose
    value passes through like any plain value; a single non-``None`` member (an
    ``Optional[X]``), guarded so a ``None`` passes through; and one dataclass among
    plain alternatives (``IssueLabel | str``), told apart at runtime by being a dict.
    Several dataclasses, or a dict-shaped alternative, are ambiguous and fall back.
    """
    members = get_args(annotation)
    if not any(_mentions_dataclass(member) for member in members):
        return var  # nothing to build: a plain value is trusted as-is

    non_none = [member for member in members if member is not types.NoneType]
    has_none = len(non_none) != len(members)

    if len(non_none) == 1:
        inner = _value_expr(non_none[0], var, namespace, building, tag)
        if inner is None:
            return None
        # A lone member beside ``None`` that holds a dataclass (a union holding none
        # passed through above) is always a real build, so guard it against ``None``.
        return f"({inner} if {var} is not None else None)"

    bases = [_unwrap(member, through_annotated=False).base for member in non_none]
    in_dataclasses = [base for base in bases if _dataclass_class(base) is not None]
    plain = [base for base in bases if _dataclass_class(base) is None]
    if len(in_dataclasses) == 1 and not any(
        _mentions_dataclass(member) or _may_accept_dict(member) for member in plain
    ):
        sub = _build_constructor(in_dataclasses[0], building)
        if sub is None:
            return None
        name = f"_b{tag}"
        namespace[name] = sub
        inner = f"({name}({var}) if isinstance({var}, dict) else {var})"
        return f"({inner} if {var} is not None else None)" if has_none else inner
    return None


def _value_expr(  # noqa: PLR0911 - a dispatch with one return per value shape
    annotation: TypingAny,
    var: str,
    namespace: dict[str, TypingAny],
    building: frozenset[TypingAny],
    tag: str,
) -> str | None:
    """Return a source expression building one value of ``annotation`` from ``var``.

    ``None`` means the shape is not one the fast constructor handles, so the caller
    falls back to validating. A plain value passes straight through (the input is
    trusted); a dataclass recurses into its own constructor; a ``list``, an
    ``Optional``, or a single-dataclass ``Union`` recurses into its element or member.

    Aliases and qualifiers are looked through. An ``Annotated`` is not: its metadata
    may coerce or reject, so a dataclass behind it is left to validation, while a
    plain value behind it passes through as any plain value does. ``building`` also
    holds the aliases being built, so a recursive alias falls back to validating
    instead of looping.
    """
    unwrapped = _unwrap(annotation, through_annotated=False)
    if any(key in building for key in unwrapped.aliases):
        return None
    building = building | set(unwrapped.aliases)
    annotation = unwrapped.base
    if isinstance(annotation, TypeVar):
        return None  # it may stand for a dataclass; validating follows the bound
    if _dataclass_class(annotation) is not None:
        sub = _build_constructor(annotation, building)
        if sub is None:
            return None
        name = f"_b{tag}"
        namespace[name] = sub
        # Build from a dict; an already-constructed instance passes through, the same
        # guard the single-dataclass union uses, so a partially built input does not
        # crash on the constructor subscripting a non-dict.
        return f"({name}({var}) if isinstance({var}, dict) else {var})"

    origin = get_origin(annotation)
    if origin is list:
        args = get_args(annotation)
        if not args or not _mentions_dataclass(args[0]):
            return var  # a list of plain values passes through
        element = _value_expr(args[0], "_item", namespace, building, f"{tag}L")
        if element is None:
            return None
        return f"[{element} for _item in {var}]"
    if origin is TypingUnion or origin is types.UnionType:
        return _union_expr(annotation, var, namespace, building, tag)
    if _mentions_dataclass(annotation):
        # A tuple, set, dict, NewType, or TypedDict hiding a dataclass: validate it.
        return None
    return var  # a plain value is trusted as-is


def _build_constructor(
    annotation: TypingAny, building: frozenset[TypingAny] = frozenset()
) -> TypingAny:
    """Generate a flat constructor that builds ``dataclass_type`` from a trusted dict.

    Returns a callable ``data -> instance`` that skips all validation: it reads each
    field straight from ``data`` (recursing into nested dataclasses and lists of
    them, filling defaults for absent keys) and calls the constructor. Returns
    ``None`` if the shape is not one it handles (a recursive dataclass, a dataclass
    inside a tuple, set, or dict, an ambiguous union, a ``Key`` facet that renames
    a field or adds a presence rule), so the caller can fall back to validating.
    The constructed instance equals what validating then constructing would build,
    with one trust-path difference: a plain container value (a
    ``list[int]``) is passed through as-is rather than rebuilt, so it may alias the
    input where the validating path returns a fresh copy.

    ``annotation`` is the dataclass, or a generic use of one (``Box[int]``), whose
    arguments fill in the fields' type parameters exactly as validation does.
    """
    dataclass_type = cast("type", _dataclass_class(annotation))
    key = _class_key(annotation, dataclass_type)
    if key in building:
        return None  # a recursive dataclass: leave it to the validating path
    building = building | {key}

    # Type hints were already resolved while building the schema. ``_value_expr``
    # and ``_field_key_spec`` both look through the wrappers themselves.
    hints = _field_hints(
        annotation, dataclass_type, get_type_hints(dataclass_type, include_extras=True)
    )
    namespace: dict[str, TypingAny] = {"_Type": dataclass_type}
    parts: list[str] = []
    for index, field in enumerate(_iter_init_fields(dataclass_type)):
        annotation = _field_annotation(hints.get(field.name, TypingAny))
        spec = _field_key_spec(annotation)
        if spec is not None and (
            spec.alias is not None
            or spec.remove
            or spec.forbidden
            or spec.inclusive is not None
            or spec.exclusive is not None
            or spec.required is not None
        ):
            # These either change which key the field reads from (or drop it) or add a
            # presence rule the flat by-name reader cannot reproduce; leave them to the
            # validating path.
            return None

        expr = _value_expr(
            annotation, f"data[{field.name!r}]", namespace, building, str(index)
        )
        if expr is None:
            return None

        if field.default is not dataclasses.MISSING:
            namespace[f"_d{index}"] = field.default
            expr = f"({expr} if {field.name!r} in data else _d{index})"
        elif field.default_factory is not dataclasses.MISSING:
            namespace[f"_f{index}"] = field.default_factory
            expr = f"({expr} if {field.name!r} in data else _f{index}())"
        parts.append(f"{field.name}={expr}")

    source = f"def _construct(data):\n    return _Type({', '.join(parts)})"
    return define_function(source, namespace, "_construct")


class _FusedDataclassSchema[ResultT](Schema[ResultT]):
    """The ``Schema(All(inner_mapping, _Constructor))`` a dataclass builds into.

    ``create_dataclass_schema`` returns one for a top-level dataclass and makes one
    for every nested dataclass field. Called as a schema it always validates
    interpreted, through the fused engine ``_install_fused_interpreted`` puts in
    place; it never arms and never swaps that engine for generated code.

    Generated code reaches it another way. A compiling schema that holds one asks
    for its *twin* (``_generated_twin``): one generated function that validates
    the mapping and constructs the instance. The generated outer calls the twin
    directly, and the twin calls the twins of the dataclasses nested under it, so
    a tree runs generated down to where the generator stops.

    Keeping the two apart is what bounds a failing validation. A twin does not
    report its own failures: it bails, and the bail travels up to the outermost
    generated function, which reruns its interpreted engine once. That engine
    calls the nested schemas, not their twins, so the rerun is interpreted all the
    way down and a failure costs one interpreted run however deep it sits. If a
    twin reran its own engine instead, every level would repeat the work of the
    levels below it (quadratic in the depth), and if compiling swapped a nested
    schema's own engine, every level would double it (exponential). Nested plain
    mappings are generated the same way (``_maybe_compile_nested``).
    """

    # Set by ``_install_fused_interpreted``: the interpreted fused engine. Absent
    # for a ``Self``-using dataclass, which keeps the combinator tower.
    _fused_engine: CompiledSchema

    # Set by ``_install_fused_interpreted`` too: the inner mapping validator and
    # the dataclass type the engine was built from, which code generation uses.
    _generation_source: tuple[TypingAny, type]

    def _generate(self, fallback: CompiledSchema) -> CompiledSchema | None:
        """Generate the fused validate-and-construct function, or ``None``.

        The schema is ``All(inner_mapping, _Constructor)``. The inner mapping is
        compiled with each validated field splatted straight into the dataclass,
        so neither the generic mapping loop nor the constructor's
        dict-comprehension runs. Any failure is passed up to the generated caller
        as a bail; only data that is not a dict (usually an instance, which it
        passes through) goes to ``fallback``. An ``ALLOW_EXTRA`` dataclass is not
        generated (``compile_mapping`` returns ``None``), since the constructor
        would reject the unknown keys the mapping keeps.
        """
        mapping, dataclass_type = self._generation_source
        if not isinstance(
            mapping, _MappingValidator
        ):  # pragma: no cover - the inner schema is always a mapping
            return None
        return compile_mapping(
            mapping,
            construct=dataclass_type,
            fallback=fallback,
            nested=True,
        )

    def _generated_twin(self) -> CompiledSchema | None:
        """Return the generated twin, generating it on first request, or ``None``.

        The code generator asks for this when a schema it is compiling holds this
        one as a field's value, and calls the twin in place of the schema. ``None``
        (a shape the generator does not handle, or a ``Self``-using dataclass with
        no fused engine to hand an instance to) is remembered too, so it is decided
        once.
        """
        twin: CompiledSchema | None = self.__dict__.get("_twin", _UNSET)
        if twin is _UNSET:
            fused = self.__dict__.get("_fused_engine")
            twin = None if fused is None else self._generate(fused)
            self._twin = twin
        return twin


class DataclassSchema[DataclassT](_FusedDataclassSchema[DataclassT]):
    """A ``Schema`` generated from a dataclass type.

    Calling it validates a mapping against the dataclass's fields and returns a
    constructed instance. ``additional_constraints`` adds per-field validators.
    Thin wrapper over ``create_dataclass_schema``; see it for the full mapping.

    It is generic in the dataclass type, so ``DataclassSchema(User)`` is a
    ``DataclassSchema[User]``, a ``Schema[User]`` whose call is typed as returning
    a ``User``. Unlike a hand-written ``Schema[User]``, the type here is derived,
    not promised.
    """

    def __init__(
        self,
        dataclass_type: type[DataclassT],
        additional_constraints: dict[str, TypingAny] | None = None,
        *,
        required: bool = False,
        extra: int | Callable[[TypingAny], int] | None = None,
        compile: bool | None = None,  # noqa: A002 - the public, re.compile-style name
    ) -> None:
        """Build and compile the schema for ``dataclass_type``."""
        self.dataclass_type = dataclass_type
        built = create_dataclass_schema(
            dataclass_type,
            additional_constraints,
            required=required,
            extra=extra,
        )
        super().__init__(built.schema, compile=compile)
        # ``built`` carries its own fused engine, but this instance recompiled the
        # ``All`` from scratch in ``super().__init__``, so it fuses again for
        # itself.
        #
        # Under LAZY ``super().__init__`` defers, and the fuse forces the build right
        # here, so a ``DataclassSchema`` stays eager. On purpose: the fused engine
        # must replace the interpreted one before anything can read it, and
        # ``create_dataclass_schema`` has already compiled every field above, so
        # deferring the thin ``All`` around them would save next to nothing.
        _install_fused_interpreted(self)

    def extend(self, *_args: TypingAny, **_kwargs: TypingAny) -> NoReturn:
        """Refuse to extend: a ``DataclassSchema`` is built from a type, not a mapping.

        ``extend`` merges keys into a mapping schema and rebuilds the same class, but
        a ``DataclassSchema`` is defined by its dataclass type and could not construct
        anything coherent from the extra keys. Build a new ``DataclassSchema``, or
        extend a plain ``Schema`` of the fields instead, rather than fail obscurely.
        """
        message = (
            "extend is not supported on a DataclassSchema; it is built from a "
            "dataclass type, not a mapping. Build a new DataclassSchema, or extend a "
            "plain Schema of the fields."
        )
        raise SchemaError(message)

    def construct(self, data: TypingAny) -> DataclassT:
        """Build the dataclass from **trusted** ``data``, skipping validation.

        This is the opt-in fast path for spots where the input is already known to be
        correct: you validated it upstream, or it is your own data round-tripping
        back in. It reads each field straight from ``data`` and constructs the
        instance, recursing into nested dataclasses and lists of them and filling
        defaults, with no type checks, no constraints, and no coercion. It is faster
        than validating, but it trusts you: a wrong type lands unchecked in the
        instance, and a plain container (a ``list``) is used as given, not copied, so
        it may alias the input where the validating call returns a fresh copy.

        Use the schema's normal call (``schema(data)``) for untrusted input; that
        validates. For a dataclass shape this fast path does not handle, ``construct``
        falls back to validating, which builds the same instance.
        """
        constructor = self._fast_constructor()
        if constructor is None:
            validated: DataclassT = Schema.__call__(self, data)
            return validated
        built: DataclassT = constructor(data)
        return built

    def _fast_constructor(self) -> TypingAny:
        """Lazily build and cache the trusted constructor (``None`` means fall back)."""
        cached = self.__dict__.get("_construct_fn", _UNSET)
        if cached is _UNSET:
            cached = _build_constructor(self.dataclass_type)
            self._construct_fn = cached
        return cached

    def _compilable(self) -> bool:
        """Report that a dataclass compiles via its inner mapping, under the ``All``."""
        return isinstance(self.schema.validators[0]._compiled, _MappingValidator)  # noqa: SLF001

    def _compile_from(self, interpreted: CompiledSchema) -> CompiledSchema:
        """Compile the dataclass into one fused validate-and-construct function.

        The schema is ``All(inner_mapping, _Constructor)``. Compile the inner mapping
        and splat the validated fields straight into the dataclass, so neither the
        generic mapping loop nor the constructor's dict-comprehension runs. Any
        failure bails to ``interpreted`` (the ``All``), which validates and
        constructs the same way. An ``ALLOW_EXTRA`` dataclass is not generated
        (``compile_mapping`` returns ``None``), since the constructor would reject
        the unknown keys the mapping keeps.

        It reads the mapping and the dataclass recorded at build time, not the live
        ``schema``, so generated code validates what ``interpreted`` validates.
        Handed a function it generated before (a second ``compile()``), it
        returns that as is: generating again would stack a new layer in front of
        the old one, and a failing input would walk every layer. It remembers every
        function it generated, not only the last: two calls crossing the ``AUTO``
        threshold at once can each generate one, and either may be the one that
        ends up installed.
        """
        generated_before: set[CompiledSchema] = self.__dict__.setdefault(
            "_generated", set()
        )
        if interpreted in generated_before:
            return interpreted

        mapping, dataclass_type = self._generation_source
        if not isinstance(
            mapping, _MappingValidator
        ):  # pragma: no cover - the inner schema is always a mapping
            return interpreted

        generated = compile_mapping(
            mapping, construct=dataclass_type, fallback=interpreted
        )
        if generated is None:
            return interpreted

        generated_before.add(generated)
        return generated

    def _generated_twin(self) -> None:
        """Offer no twin: a ``DataclassSchema`` compiles itself, by its own flag.

        One a caller placed inside another schema (in an ``Annotated``, say) keeps
        the ``compile`` choice it was built with, so the schema holding it calls it
        as built rather than generating code for it on the side.
        """
        return


# The presence each TypedDict qualifier sets. ``ReadOnly`` (PEP 705) only forbids
# mutation, so it leaves presence alone.
_QUALIFIER_PRESENCE = {RequiredHint: True, NotRequired: False}


def _typeddict_presence(annotation: TypingAny, *, default_required: bool) -> bool:
    """Read a TypedDict field's required-ness from its ``Required``/``NotRequired``.

    The qualifier is found with ``_unwrap``, so it may sit inside ``Annotated``,
    under ``ReadOnly``, or behind an alias, in any order. The annotation itself is
    left alone: the translator and the ``Key`` lookup look through the same
    qualifiers. Without one the field keeps ``default_required``, the presence its
    class and totality already imply.
    """
    presence = [
        _QUALIFIER_PRESENCE[qualifier]
        for qualifier in _unwrap(annotation).qualifiers
        if qualifier in _QUALIFIER_PRESENCE
    ]
    return presence[0] if presence else default_required


def _typeddict_mapping(
    annotation: TypingAny,
    typeddict_type: TypingAny,
    constraints: dict[str, TypingAny],
    self_refs: dict[TypingAny, _RecursiveSchemaRef],
    extra: ExtraPolicy | None,
) -> dict[TypingAny, TypingAny]:
    """Build the mapping schema for a TypedDict's fields.

    ``annotation`` is how the TypedDict was named: ``typeddict_type`` itself, or a
    use like ``Page[int]`` whose arguments fill in the fields' type parameters.
    """
    hints = _resolved_field_hints(annotation, typeddict_type)

    # A field's presence comes from two sources, in order. An explicit
    # ``Required``/``NotRequired`` wrapper on the resolved annotation wins, and it is
    # the only one ``__required_keys__`` misses: under ``from __future__ import
    # annotations`` the wrapper is a string at class-creation time, so Python cannot
    # see it. Otherwise ``__required_keys__`` decides, which stays correct across
    # inheritance and per-base ``total`` where the class's own ``__total__`` does not
    # (a required field inherited into a ``total=False`` child, and the reverse).
    required_keys = typeddict_type.__required_keys__
    _check_constraint_names(typeddict_type.__name__, constraints, hints)

    mapping: dict[TypingAny, TypingAny] = {}
    for name, field_type in hints.items():
        try:
            value_schema = _annotation_to_schema(field_type, self_refs, extra)
            required = _typeddict_presence(
                field_type, default_required=name in required_keys
            )
        except _UnsupportedAnnotationError as exc:
            message = f"field {name!r} of {typeddict_type.__name__!r}: {exc}"
            raise SchemaError(message) from exc
        if name in constraints:
            value_schema = All(value_schema, constraints[name])

        # A TypedDict is a plain dict at runtime: nothing is constructed and a field
        # has no default, so Forbidden/Remove need none and absence is fine.
        key = _key_from_spec(
            name,
            _field_key_spec(field_type),
            inferred_required=required,
            default=UNDEFINED,
            has_default=False,
            constructs=False,
        )
        mapping[key] = value_schema

    return mapping


def create_typeddict_schema(
    typeddict_type: TypingAny,
    additional_constraints: dict[str, TypingAny] | None = None,
    *,
    extra: int | Callable[[TypingAny], int] | None = None,
    _self_refs: dict[TypingAny, _RecursiveSchemaRef] | None = None,
) -> Schema:
    """Build a ``Schema`` that validates a mapping against a TypedDict.

    Each field's annotation becomes a validator, the same mapping a dataclass uses
    (a parameterized generic keeps its element types, a nested dataclass or
    TypedDict recurses, ``X | None`` becomes ``Maybe(X)``). A field in the
    TypedDict's required keys is ``Required``, the rest ``Optional``;
    ``total=False`` and ``Required``/``NotRequired`` are honored.
    ``additional_constraints`` maps a field name to an extra validator, run after
    the type check with ``All``. The validated mapping is returned unchanged: a
    TypedDict is a plain dict at runtime, so nothing is constructed. A
    self-referential or mutually recursive TypedDict is supported, and so is a
    generic one passed with its arguments (``Page[int]``).

    Keys beyond the fields follow ``extra``. Left at None, the TypedDict's own PEP
    728 declaration decides: ``closed=True`` rejects them (the default anyway),
    ``extra_items=X`` accepts them and validates each value as ``X``, and an
    explicit ``closed=False`` accepts them as they are. A policy passed in, here or
    inherited from an enclosing schema, wins over the declaration.
    """
    cls = _typeddict_class(typeddict_type)
    if cls is None:
        message = (
            f"create_typeddict_schema expects a TypedDict type, got {typeddict_type!r}"
        )
        raise SchemaError(message)
    try:
        _refuse_parameterized_typeddict_base(typeddict_type, cls)
    except _UnsupportedAnnotationError as exc:
        raise SchemaError(str(exc)) from exc

    # Register the deferred reference before field schemas are built.
    self_refs = dict(_self_refs or {})
    ref = _RecursiveSchemaRef()
    self_refs[_PolicyKey(_class_key(typeddict_type, cls), extra)] = ref
    mapping = _typeddict_mapping(
        typeddict_type, cls, additional_constraints or {}, self_refs, extra
    )

    if extra is None:
        try:
            declared = _declared_extra_items(
                cls, _class_substitution(typeddict_type, cls)
            )
            if declared is not _UNDECLARED and declared is not _CLOSED:
                # A TypedDict's keys are strings, so a ``str`` key catches every
                # key that is not a field. A field's own key still matches first.
                mapping[str] = _annotation_to_schema(declared, self_refs, extra)
        except _UnsupportedAnnotationError as exc:
            message = f"extra_items of {cls.__name__!r}: {exc}"
            raise SchemaError(message) from exc

    # ``compile=False`` never arms, under any policy: see ``_mark_cycle``.
    inner = Schema(
        mapping, extra=_policy(extra), compile=False if ref.on_cycle else None
    )
    ref.bind(inner)

    return inner


# ``closed=True`` (or ``extra_items=Never``): no keys beyond the fields.
_CLOSED: TypingAny = object()

# Neither the TypedDict nor any of its bases says anything about extra keys.
_UNDECLARED: TypingAny = object()

# Stands in for an attribute a TypedDict class does not have.
_ABSENT: TypingAny = object()


def _declared_extra_items(
    cls: type,
    substitution: dict[TypingAny, TypingAny],
    seen: set[type] | None = None,
) -> TypingAny:
    """Return what a TypedDict declares about keys beyond its fields (PEP 728).

    ``_CLOSED`` for ``closed=True`` or an ``extra_items`` that no value satisfies
    (``Never``, also under ``ReadOnly`` or filled in for a type parameter), the
    value type for ``extra_items=X`` (``None`` included: extra values must then be
    None), ``object`` for an explicit ``closed=False``, and ``_UNDECLARED`` when
    neither the class nor any base says anything. A class that declares nothing
    takes its bases' declaration, as the PEP specifies; the attributes alone do
    not show that, since a subclass reads as undeclared.

    The attributes are read with fallbacks: ``typing_extensions`` sets them today,
    ``typing`` will once the PEP lands there, and a TypedDict from an older
    ``typing`` has neither. A base reached again through a diamond is read once.
    """
    closed = getattr(cls, "__closed__", None)
    extra_items = getattr(cls, "__extra_items__", _ABSENT)
    sentinels = [
        marker
        for marker in (
            getattr(typing, "NoExtraItems", _ABSENT),
            getattr(_typing_extensions(), "NoExtraItems", _ABSENT),
        )
        if marker is not _ABSENT
    ]
    if not sentinels:
        # A ``typing_extensions`` from before the ``NoExtraItems`` sentinel puts
        # ``__extra_items__ = None`` and ``__closed__ = False`` on every
        # TypedDict, declared or not, so there they say nothing.
        if extra_items is None:
            extra_items = _ABSENT
        if closed is False:
            closed = None
    undeclared = (_ABSENT, *sentinels)

    if closed:
        return _CLOSED
    if not any(extra_items is marker for marker in undeclared):
        value = _substitute(_resolve_in_class(cls, extra_items), substitution)
        return _CLOSED if _unwrap(value).base in (Never, NoReturn) else value
    if closed is False:
        return object

    seen = seen if seen is not None else set()
    for origin, bound in _generic_bases(cls, substitution):
        if origin in seen:
            continue
        seen.add(origin)
        declared = _declared_extra_items(origin, bound, seen)
        if declared is not _UNDECLARED:
            return declared
    return _UNDECLARED


def _resolve_in_class(cls: type, value: TypingAny) -> TypingAny:
    """Resolve a type written in a class statement the way a field annotation resolves.

    ``extra_items="Node"`` or ``class Sub(Box["int"])`` holds a forward reference,
    often to the class itself, so it is evaluated where the class's fields are: in
    the class's module, with its own namespace and type parameters in scope. That
    also turns ``None`` into ``NoneType``, as it does for a field.
    """
    module = sys.modules.get(cls.__module__)
    local_names = dict(vars(cls))
    local_names.update(
        (param.__name__, param) for param in getattr(cls, "__type_params__", ())
    )
    carrier = types.SimpleNamespace(__annotations__={"value": value})
    try:
        hints = get_type_hints(
            carrier,
            globalns=vars(module) if module is not None else {},
            localns=local_names,
            include_extras=True,
        )
    except Exception as exc:
        raise _UnsupportedAnnotationError(
            value, f"cannot be resolved ({exc})."
        ) from exc
    return hints["value"]


class TypedDictSchema[TypedDictT](Schema[TypedDictT]):
    """A ``Schema`` generated from a TypedDict type.

    Calling it validates a mapping against the TypedDict's fields and returns the
    validated mapping, typed as the TypedDict. Unlike a dataclass, nothing is
    constructed: a TypedDict is a plain dict at runtime, so the validated dict is
    the result (dict in, dict out, at no construction cost). ``additional_constraints``
    adds per-field validators. Thin wrapper over ``create_typeddict_schema``.

    It is generic in the TypedDict type, so ``TypedDictSchema(Config)`` is a
    ``TypedDictSchema[Config]``, a ``Schema[Config]`` whose call is typed as
    returning a ``Config``. Unlike a hand-written ``Schema[Config]``, the type here
    is derived, not promised.
    """

    def __init__(
        self,
        typeddict_type: type[TypedDictT],
        additional_constraints: dict[str, TypingAny] | None = None,
        *,
        extra: int | Callable[[TypingAny], int] | None = None,
        compile: bool | None = None,  # noqa: A002 - the public, re.compile-style name
    ) -> None:
        """Build and compile the schema for ``typeddict_type``."""
        self.typeddict_type = typeddict_type
        built = create_typeddict_schema(
            typeddict_type,
            additional_constraints,
            extra=extra,
        )
        # ``built.schema`` is the raw mapping, so its policy has to be passed again
        # when re-wrapping (the one ``extra`` resolved to, after the TypedDict's own
        # declaration); the dataclass path gets away without it because there the
        # policy is baked into an inner Schema wrapped in ``All``.
        #
        # Under LAZY this one defers like any other schema. That is safe: the mapping
        # it compiles holds the recursive reference ``built`` was bound to, so a
        # later build resolves exactly as one made here would.
        super().__init__(built.schema, extra=built.extra, compile=compile)

    def extend(self, *_args: TypingAny, **_kwargs: TypingAny) -> NoReturn:
        """Refuse to extend: a ``TypedDictSchema`` is built from a type, not a mapping.

        ``extend`` merges keys and rebuilds the same class, but a ``TypedDictSchema``
        is defined by its TypedDict type. Build a new ``TypedDictSchema``, or extend a
        plain ``Schema`` of the fields instead, rather than fail obscurely.
        """
        message = (
            "extend is not supported on a TypedDictSchema; it is built from a "
            "TypedDict type, not a mapping. Build a new TypedDictSchema, or extend a "
            "plain Schema of the fields."
        )
        raise SchemaError(message)

    def construct(self, data: TypingAny) -> TypedDictT:
        """Return **trusted** ``data`` typed as the TypedDict, skipping validation.

        A TypedDict is a plain dict at runtime, so for input you already know is
        correct this is the dict itself, returned unchanged with no checks. It is the
        opt-in fast path; use the normal call (``schema(data)``) for untrusted input.
        """
        trusted: TypedDictT = data
        return trusted
