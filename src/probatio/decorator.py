"""The ``probatio`` decorator: validate a callable's arguments from its annotations.

Where the voluptuous-compatible ``validate`` wants a schema named per argument,
``probatio`` reads the signature and infers a validator for each annotated
parameter, the same way ``DataclassSchema`` reads a dataclass. An unannotated
parameter (``self``, ``cls``, a bare ``*args``) is left alone, so it drops onto a
method without ceremony. It works on a coroutine function too, awaiting the call
before validating the result.
"""

from __future__ import annotations

import importlib
import inspect
import sys
import threading
import typing
from functools import wraps

from probatio.dataclass_schema import (
    _annotation_to_schema,
    _NotATypeError,
    _UnsupportedAnnotationError,
)
from probatio.error import Invalid, SchemaError
from probatio.schema import ALLOW_EXTRA, Schema
from probatio.validators import All
from probatio.validators.combinators import _branch_holds_mapping

# ``probatio`` preserves the decorated callable's signature for callers: the
# wrapper forwards ``*args, **kwargs`` (so it cannot pass a ParamSpec through
# directly), is typed ``Any`` internally, and is cast back to the callable's own
# ``(**P) -> R``. For a coroutine function ``R`` is the awaitable it returns, so
# one cast covers both the sync and the async wrapper.

# Only these parameter kinds map to a named schema. ``*args``/``**kwargs`` carry
# no single value to validate, so they are skipped, and a constraint cannot target
# them.
_VALIDATED_KINDS = (
    inspect.Parameter.POSITIONAL_ONLY,
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
    inspect.Parameter.KEYWORD_ONLY,
)

_RETURN = "return"

# Distinguishes "no schema for this parameter" from a schema of ``None`` (which
# means the value must be ``None``): ``_annotation_to_schema(None)`` returns
# ``None``, and a constraint value may legitimately be ``None`` too.
_UNSET: typing.Any = object()


def _identity(value: typing.Any) -> typing.Any:
    """Return the value unchanged (the no-op schema when there is nothing to run)."""
    return value


def _name(func: typing.Callable[..., typing.Any]) -> str:
    """Name ``func`` for an error message, falling back to its repr."""
    return getattr(func, "__name__", repr(func))


def _infer(
    func: typing.Callable[..., typing.Any], where: str, annotation: typing.Any
) -> typing.Any:
    """Translate one annotation into its validator, naming ``where`` on a refusal.

    An annotation is mapped like a dataclass field: a type says what the value is,
    and an annotation that cannot be validated is refused when the decorator is
    applied, not on the first call.

    A validator instance (``Range(min=0)``), a ``Schema``, or a bare function used
    as the annotation is the common case of that, and almost never what the writer
    meant, so it gets its own message pointing at the two places a validator
    belongs: the ``constraints`` map, or ``Annotated[type, validator]``.
    """
    try:
        return _annotation_to_schema(annotation, {}, None)
    except _UnsupportedAnnotationError as exc:
        if (
            isinstance(exc, _NotATypeError)
            and exc.annotation is annotation
            and callable(annotation)
        ):
            message = (
                f"probatio: {where} of {_name(func)!r} is annotated with a validator "
                f"({annotation!r}), but an annotation must be a type. Put the "
                f"validator in constraints, or use Annotated[type, validator]."
            )
        else:
            message = f"probatio: {where} of {_name(func)!r}: {exc}"
        raise SchemaError(message) from exc


def _check_constraints(
    func: typing.Callable[..., typing.Any],
    constraints: dict[str, typing.Any],
    signature: inspect.Signature,
) -> None:
    """Reject a constraint that names no parameter, or a variadic one."""
    unknown = sorted(
        repr(name) for name in constraints if name not in signature.parameters
    )
    if unknown:
        message = f"probatio: constraint names no such parameter: {', '.join(unknown)}"
        raise SchemaError(message)
    variadic = sorted(
        repr(name)
        for name in constraints
        if signature.parameters[name].kind not in _VALIDATED_KINDS
    )
    if variadic:
        message = (
            f"probatio: cannot constrain the variadic parameter {', '.join(variadic)} "
            f"of {_name(func)!r}"
        )
        raise SchemaError(message)


class _UnresolvedError(SchemaError):
    """An annotation names something that does not exist (yet).

    Raised while decorating, it defers building the validators to the first call,
    since the name may well be defined by then: a class written below the function
    that uses it. Raised again on a call, it is the error the caller sees.
    """


class _AnnotationsOf:
    """Carry some of a callable's annotations into ``get_type_hints``.

    ``get_type_hints`` reads ``__annotations__`` and finds the globals (and type
    parameters) to evaluate them in through ``__wrapped__``, so this resolves the
    chosen annotations as the callable's own, without touching the callable.
    """

    def __init__(
        self, func: typing.Callable[..., typing.Any], annotations: dict[str, typing.Any]
    ) -> None:
        """Hold ``annotations``, resolved in the scope of ``func``."""
        self.__annotations__ = annotations
        self.__wrapped__ = func
        self.__type_params__ = getattr(func, "__type_params__", ())


def _where(name: str) -> str:
    """Name a validated annotation in a message: a parameter, or the return."""
    return "the return" if name == _RETURN else f"parameter {name!r}"


def _unresolved(
    func: typing.Callable[..., typing.Any],
    name: str,
    exc: Exception,
    owner: type | None = None,
) -> SchemaError:
    """Build the error for an annotation that does not resolve, naming where it is.

    ``owner`` is the base class that declares an inherited field, named so the
    message points at the annotation that failed rather than at the class
    decorated. A name that does not exist (yet) is an ``_UnresolvedError``, so
    decorating can defer to the first call. Anything else is a plain
    ``SchemaError``.
    """
    declared = f" (declared on {owner.__name__!r})" if owner is not None else ""
    message = (
        f"probatio cannot resolve the annotation of {_where(name)} of "
        f"{_name(func)!r}{declared}: {exc}"
    )
    failure = _UnresolvedError if isinstance(exc, NameError) else SchemaError
    return failure(message)


def _signature(func: typing.Callable[..., typing.Any]) -> inspect.Signature:
    """Read the signature of ``func``, even with an annotation that cannot resolve.

    Only the parameters' names, kinds, and defaults are used from it; the
    annotations are resolved separately (``_resolve_hints``). Python 3.14
    evaluates annotations when they are first read (PEP 649), so a class defined
    further down raises NameError here; the read is then retried with the
    annotations left as forward references. Before 3.14 an annotation was
    evaluated at definition (or is a string), so the plain read cannot fail on a
    missing name.
    """
    try:
        return inspect.signature(func)
    except NameError:  # pragma: >=3.14 cover
        annotationlib = importlib.import_module("annotationlib")
        forward_references = {"annotation_format": annotationlib.Format.FORWARDREF}
        return inspect.signature(func, **forward_references)


def _resolve_hints(
    func: typing.Callable[..., typing.Any],
    needed: set[str],
) -> dict[str, typing.Any]:
    """Resolve only the annotations that are validated.

    An unrelated annotation (a skipped ``*args``, or the return when return
    validation is off) is never resolved, so a forward reference there cannot break
    decoration. A failure names the annotation behind it (see ``_unresolved``).

    The callable itself is never touched: the chosen annotations are resolved
    through a stand-in (``_hints_of``). Narrowing ``func.__annotations__`` in place
    would let a call racing the first build see the narrowed dict.
    """
    if getattr(func, "__no_type_check__", False):
        # ``@typing.no_type_check`` opts out of annotations being types at all;
        # ``get_type_hints`` returns nothing for it, and so does this.
        return {}

    try:
        annotations = getattr(func, "__annotations__", None) or {}
    except NameError:  # pragma: >=3.14 cover
        # Python 3.14 evaluates annotations when first read (PEP 649), so one
        # naming something not defined yet raises, even an unrelated one. Read as
        # forward references, only a validated one can then fail below.
        annotationlib = importlib.import_module("annotationlib")
        annotations = annotationlib.get_annotations(
            func, format=annotationlib.Format.FORWARDREF
        )

    wanted = {name: value for name, value in annotations.items() if name in needed}
    if not wanted:
        return {}
    try:
        return _hints_of(func, wanted)
    except Exception:  # noqa: BLE001 - every failure is diagnosed below
        failures = list(_failures(func, wanted))

    # A name that is not defined yet defers to the first call, but only once
    # nothing else is wrong: a malformed annotation is reported right away.
    name, owner, exc = next(
        (failure for failure in failures if not isinstance(failure[2], NameError)),
        failures[0],
    )
    raise _unresolved(func, name, exc, owner) from exc


def _failures(
    func: typing.Callable[..., typing.Any], wanted: dict[str, typing.Any]
) -> typing.Iterator[tuple[str, type | None, Exception]]:
    """Resolve each annotation on its own, yielding every one that fails.

    Each failure comes with its field name, the base class declaring it when that
    is not the class decorated, and the exception. A class's bases are checked
    too, since their annotations are resolved along with its own.
    """
    if not isinstance(func, type):
        for name, value in wanted.items():
            try:
                _hints_of(func, {name: value})
            except Exception as exc:  # noqa: BLE001 - any failure points here
                yield name, None, exc
        return

    for owner in reversed(func.__mro__):
        own = wanted if owner is func else _own_annotations(owner)
        for name, value in own.items():
            try:
                _owner_hints(owner, {name: value})
            except Exception as exc:  # noqa: BLE001 - any failure points here
                yield name, None if owner is func else owner, exc


def _hints_of(
    func: typing.Callable[..., typing.Any], annotations: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Resolve ``annotations`` as ``get_type_hints(func)`` would resolve them.

    For a function, method, or other callable, a stand-in carries them with
    ``func`` as its ``__wrapped__``, so they are evaluated in its globals and type
    parameters. A class is resolved through its MRO, each class in its own
    namespace (``_class_hints``).
    """
    if isinstance(func, type):
        return _class_hints(func, annotations)
    return typing.get_type_hints(_AnnotationsOf(func, annotations), include_extras=True)


def _class_hints(
    cls: type, annotations: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Resolve a class's hints, with ``annotations`` standing in for its own.

    The annotations its bases declare are resolved too, as ``get_type_hints``
    does: a dataclass's inherited fields are parameters of its ``__init__``.
    """
    hints: dict[str, typing.Any] = {}
    for owner in reversed(cls.__mro__):
        own = annotations if owner is cls else _own_annotations(owner)
        if own:
            hints.update(_owner_hints(owner, own))
    return hints


def _own_annotations(owner: type) -> dict[str, typing.Any]:
    """Read the annotations ``owner`` declares itself, left unresolved if need be.

    From Python 3.14 reading them evaluates them (PEP 649), so one naming a class
    not defined yet raises NameError on the read; it is then read as a forward
    reference, to fail (and be named) when it is resolved.
    """
    try:
        return inspect.get_annotations(owner)
    except NameError:  # pragma: >=3.14 cover
        annotationlib = importlib.import_module("annotationlib")
        forward_references: dict[str, typing.Any] = annotationlib.get_annotations(
            owner, format=annotationlib.Format.FORWARDREF
        )
        return forward_references


def _owner_hints(
    owner: type, annotations: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Resolve ``annotations`` in the namespace of the class ``owner`` declares them in.

    A bare stand-in class carries them. Handed the namespaces ``get_type_hints``
    would pick for ``owner`` (its module and its class body, the module winning a
    clash) and the type parameters of ``owner``, they evaluate as declared there.
    """
    stand_in = type(
        owner.__name__,
        (),
        {"__annotations__": annotations, "__module__": owner.__module__},
    )
    stand_in.__type_params__ = getattr(owner, "__type_params__", ())
    module = sys.modules.get(owner.__module__)
    return typing.get_type_hints(
        stand_in,
        globalns=dict(vars(owner)),
        localns=dict(vars(module)) if module is not None else {},
        include_extras=True,
    )


def _parameter_schema(
    func: typing.Callable[..., typing.Any],
    signature: inspect.Signature,
    constraints: dict[str, typing.Any],
    hints: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    """Map each annotated (or constrained) parameter to the validator it runs.

    A parameter's annotation becomes its validator; a matching entry in
    ``constraints`` runs after it with ``All``, exactly as a dataclass's
    ``additional_constraints`` layer on the field's type.
    """
    mapping: dict[str, typing.Any] = {}
    for name, parameter in signature.parameters.items():
        if parameter.kind not in _VALIDATED_KINDS:
            continue
        if name in hints:
            inferred = _infer(func, f"parameter {name!r}", hints[name])
        else:
            inferred = _UNSET
        extra = constraints.get(name, _UNSET)
        if inferred is not _UNSET and extra is not _UNSET:
            mapping[name] = _own_policy(All(inferred, extra))
        elif inferred is not _UNSET:
            mapping[name] = _own_policy(inferred)
        elif extra is not _UNSET:
            mapping[name] = _own_policy(extra)
    return mapping


def _own_policy(schema: typing.Any) -> typing.Any:
    """Give a parameter's schema its own extra-key policy.

    The call as a whole allows extra keys (parameters that are not validated pass
    through), and a schema hands that policy down to the mappings inside it. A
    parameter must not inherit it: a ``dict[int, str]`` has to reject a key that is
    not an ``int``. A nested ``Schema`` compiles under its own policy, so a fragment
    that holds a mapping is wrapped in one. Anything else validates the same under
    either policy and is left alone, which keeps the wrapper off the call path.
    """
    if _branch_holds_mapping(schema):
        return Schema(schema)

    return schema


def _return_schema(
    func: typing.Callable[..., typing.Any],
    returns: typing.Any,
    hints: dict[str, typing.Any],
) -> typing.Callable[[typing.Any], typing.Any]:
    """Resolve the ``returns`` argument to the validator run on the result.

    ``None`` (the default) skips return validation, ``True`` validates against the
    ``-> R`` annotation, and any other value is used as the schema directly.
    """
    if returns is None or returns is False:
        return _identity
    if returns is True:
        if _RETURN not in hints:
            message = (
                f"probatio: returns=True needs a return annotation on {_name(func)!r}"
            )
            raise SchemaError(message)
        inferred = _infer(func, "the return", hints[_RETURN])
        return Schema(inferred)
    return Schema(returns)


def _raising(
    schema: typing.Callable[[typing.Any], typing.Any],
    error: typing.Callable[[Invalid], BaseException],
) -> typing.Callable[[typing.Any], typing.Any]:
    """Wrap ``schema`` so a failure raises ``error(invalid)`` instead.

    The original ``Invalid`` stays reachable as ``__cause__``, so its ``path``
    and its sub errors are not lost to the caller's own exception.
    """

    def validate(value: typing.Any) -> typing.Any:
        """Run ``schema``, translating a validation failure."""
        try:
            return schema(value)
        except Invalid as exc:
            raise error(exc) from exc

    return validate


@typing.overload
def probatio[**P, R](
    constraints: typing.Callable[P, R], /
) -> typing.Callable[P, R]: ...


@typing.overload
def probatio[**P, R](
    constraints: dict[str, typing.Any] | None = ...,
    returns: typing.Any = ...,
    *,
    error: typing.Callable[[Invalid], BaseException] | None = ...,
) -> typing.Callable[[typing.Callable[P, R]], typing.Callable[P, R]]: ...


def probatio(
    constraints: typing.Any = None,
    returns: typing.Any = None,
    *,
    error: typing.Callable[[Invalid], BaseException] | None = None,
) -> typing.Any:
    """Validate a callable's arguments (and optionally its result) from annotations.

    Each annotated parameter is validated against its type, coercing where the
    annotation says so, so the body receives the validated value::

        @probatio
        def area(width: int, height: int) -> int:
            return width * height

    ``constraints`` is an optional ``{parameter: validator}`` map that layers an
    extra rule after the inferred type check, the same shape as a dataclass's
    ``additional_constraints``. ``returns`` opts into result validation: ``True``
    validates against the ``-> R`` annotation, or pass a schema to validate against
    it directly::

        @probatio({"name": Length(min=2)}, returns=User)
        def make(name: str, age: int) -> User: ...

    ``error`` raises an exception of your own when an argument is invalid: it is
    called with the ``Invalid`` and the result is raised from it. Pass the
    exception class a library already raises, so its callers need one
    ``except``::

        @probatio(error=ClientValueError)
        def fetch(limit: Annotated[int, Range(min=0)]) -> list[Item]: ...

    Only argument validation is translated. A failing result, a malformed call,
    and anything the body raises propagate unchanged.

    A coroutine function is validated the same way, awaiting the call before the
    result schema runs. Unannotated parameters (``self``, ``cls``, a bare
    ``*args``) are left alone. The undecorated callable stays reachable through the
    standard ``__wrapped__`` attribute for a trusted, unvalidated call.
    """
    # Bare ``@probatio``: the decorated callable arrives as the first argument.
    if callable(constraints) and not isinstance(constraints, dict):
        return _decorate(constraints, {}, None, None)

    if error is not None and not callable(error):
        message = (
            f"probatio: error must be an exception class or callable, not {error!r}"
        )
        raise SchemaError(message)

    def decorate[**P, R](func: typing.Callable[P, R]) -> typing.Callable[P, R]:
        """Wrap ``func`` so its arguments and result are validated."""
        return _decorate(func, constraints or {}, returns, error)

    return decorate


def _decorate[**P, R](
    func: typing.Callable[P, R],
    constraints: dict[str, typing.Any],
    returns: typing.Any,
    error: typing.Callable[[Invalid], BaseException] | None,
) -> typing.Callable[P, R]:
    """Build the validating wrapper around ``func``, now or on its first call.

    An annotation naming a class that is not defined yet (written further down,
    the usual reason) cannot be translated at decoration. The wrapper is then
    built on the first call instead, when the class most likely exists. If it
    still does not, that call raises the ``SchemaError`` naming the parameter.
    Every other problem with the annotations is still reported at decoration.
    """
    try:
        return _build(func, constraints, returns, error)
    except _UnresolvedError:
        return _deferred(func, constraints, returns, error)


def _deferred[**P, R](
    func: typing.Callable[P, R],
    constraints: dict[str, typing.Any],
    returns: typing.Any,
    error: typing.Callable[[Invalid], BaseException] | None,
) -> typing.Callable[P, R]:
    """Wrap ``func`` so its validating wrapper is built on the first call.

    Until the build succeeds, each call tries again, so a name defined between
    two calls is picked up. Once built, calls go straight to the built wrapper.
    """
    built: list[typing.Callable[..., typing.Any]] = []
    # Concurrent first calls build once; the lock is held for the check and the
    # build only, never while the wrapped function runs.
    lock = threading.Lock()

    def wrapper_for_call() -> typing.Callable[..., typing.Any]:
        """Return the built wrapper, building it on the first call."""
        with lock:
            if not built:
                try:
                    built.append(_build(func, constraints, returns, error))
                except _UnresolvedError as exc:
                    # Raised fresh from the cause, so the caller sees a plain
                    # SchemaError rather than the private marker class.
                    raise SchemaError(str(exc)) from exc.__cause__
            return built[0]

    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def async_wrapper(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """Build the validators if needed, then validate and await ``func``."""
            return await wrapper_for_call()(*args, **kwargs)

        return typing.cast("typing.Callable[P, R]", async_wrapper)

    @wraps(func)
    def wrapper(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        """Build the validators if needed, then validate and call ``func``."""
        return wrapper_for_call()(*args, **kwargs)

    return typing.cast("typing.Callable[P, R]", wrapper)


def _build[**P, R](
    func: typing.Callable[P, R],
    constraints: dict[str, typing.Any],
    returns: typing.Any,
    error: typing.Callable[[Invalid], BaseException] | None,
) -> typing.Callable[P, R]:
    """Build the validating wrapper (sync or async) around ``func``."""
    signature = _signature(func)
    _check_constraints(func, constraints, signature)

    needed = {
        name
        for name, parameter in signature.parameters.items()
        if parameter.kind in _VALIDATED_KINDS
    }
    if returns is True:
        needed.add(_RETURN)
    hints = _resolve_hints(func, needed)

    parameter_schema = _parameter_schema(func, signature, constraints, hints)
    input_schema: typing.Callable[[typing.Any], typing.Any] = (
        Schema(parameter_schema, extra=ALLOW_EXTRA) if parameter_schema else _identity
    )
    if error is not None and parameter_schema:
        input_schema = _raising(input_schema, error)
    output_schema = _return_schema(func, returns, hints)

    def bind(
        args: tuple[typing.Any, ...], kwargs: dict[str, typing.Any]
    ) -> inspect.BoundArguments:
        """Bind the call, validate the named arguments, and write them back.

        This is the semantic reference: ``Signature.bind`` raises the exact
        ``TypeError`` a malformed call deserves and handles every signature
        shape. It is also slow (microseconds of ``inspect`` machinery), so
        regular calls take the fast binder below and land here only when the
        signature is variadic or the call is malformed.
        """
        bound = signature.bind(*args, **kwargs)
        named = {
            name: value
            for name, value in bound.arguments.items()
            if signature.parameters[name].kind in _VALIDATED_KINDS
        }
        bound.arguments.update(input_schema(named))
        return bound

    rebind = _build_rebind(signature, input_schema, bind)

    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def async_wrapper(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """Validate the arguments, await ``func``, then validate the result."""
            call_args, call_kwargs = rebind(args, kwargs)
            result = await func(*call_args, **call_kwargs)
            return output_schema(result)

        return typing.cast("typing.Callable[P, R]", async_wrapper)

    @wraps(func)
    def wrapper(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        """Validate the arguments, call ``func``, then validate the result."""
        call_args, call_kwargs = rebind(args, kwargs)
        return output_schema(func(*call_args, **call_kwargs))

    return typing.cast("typing.Callable[P, R]", wrapper)


def _build_rebind(
    signature: inspect.Signature,
    input_schema: typing.Callable[[typing.Any], typing.Any],
    bind_slow: typing.Callable[
        [tuple[typing.Any, ...], dict[str, typing.Any]], inspect.BoundArguments
    ],
) -> typing.Callable[
    [tuple[typing.Any, ...], dict[str, typing.Any]],
    tuple[tuple[typing.Any, ...], dict[str, typing.Any]],
]:
    """Build the per-call binder: plain dict work for a regular call.

    ``Signature.bind`` walks the parameters in pure Python on every call, which
    dwarfs the validation the decorator exists to do. For a signature without
    variadic parameters, a well-formed call binds with a handful of dict and set
    operations instead: leading positionals map to the leading parameter names,
    every keyword must name a keyword-assignable parameter it does not collide
    with, and every parameter without a default must be supplied. Those four
    checks are exactly the cases ``Signature.bind`` rejects on such a signature,
    so any call failing them is handed to ``bind_slow``, which raises the exact
    ``TypeError`` (the fast path never invents its own error), and a variadic
    signature (``*args``/``**kwargs``) always takes ``bind_slow``.
    """

    def slow(
        args: tuple[typing.Any, ...], kwargs: dict[str, typing.Any]
    ) -> tuple[tuple[typing.Any, ...], dict[str, typing.Any]]:
        """Delegate to the reference binder, normalizing to (args, kwargs)."""
        bound = bind_slow(args, kwargs)
        return bound.args, bound.kwargs

    parameters = list(signature.parameters.values())
    if any(parameter.kind not in _VALIDATED_KINDS for parameter in parameters):
        return slow

    positional = tuple(
        parameter.name
        for parameter in parameters
        if parameter.kind is not inspect.Parameter.KEYWORD_ONLY
    )
    position = {name: index for index, name in enumerate(positional)}
    keyword_ok = frozenset(
        parameter.name
        for parameter in parameters
        if parameter.kind is not inspect.Parameter.POSITIONAL_ONLY
    )
    required = frozenset(
        parameter.name
        for parameter in parameters
        if parameter.default is inspect.Parameter.empty
    )
    max_positional = len(positional)

    def rebind(
        args: tuple[typing.Any, ...], kwargs: dict[str, typing.Any]
    ) -> tuple[tuple[typing.Any, ...], dict[str, typing.Any]]:
        """Bind and validate fast when the call is regular, exactly otherwise."""
        count = len(args)
        if count > max_positional:
            return slow(args, kwargs)
        named = dict(zip(positional, args, strict=False))
        for key in kwargs:
            # Unknown keyword, positional-only passed by name, or a keyword
            # colliding with a filled positional slot: all bind errors.
            if key not in keyword_ok or position.get(key, count) < count:
                return slow(args, kwargs)
        if kwargs:
            named.update(kwargs)
        if not required <= named.keys():
            return slow(args, kwargs)
        validated = input_schema(named)
        if validated is named:
            # The identity schema (nothing to validate): forward the call as-is.
            return args, kwargs
        return (
            tuple(validated[name] for name in positional[:count]),
            {key: validated[key] for key in kwargs},
        )

    return rebind
