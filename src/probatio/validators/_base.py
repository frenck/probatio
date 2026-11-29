"""Shared base for probatio's built-in validators."""

from __future__ import annotations

from typing import Any, Protocol

from probatio._compile import MRO_OF, NAMESPACE_OF
from probatio._messages import render
from probatio.error import Invalid, SchemaError


class _SafeValidator:
    """Base for validators that always raise ``Invalid`` on failure.

    The safe-validator contract, the library's #1 invariant: on *any* input, a
    built-in validator may return a value or raise a subclass of ``Invalid``, and
    nothing else. It must never leak a ``ValueError``, ``TypeError``,
    ``AttributeError``, a parser exception, or any other type, no matter how hostile
    the value. The engine calls back into validators with untrusted data, so a leak
    here is a real defect (it escapes the ``MultipleInvalid`` a caller catches), not
    a stylistic one. A validator that calls into code which may raise must catch and
    re-raise as ``Invalid``.

    A validator that only inspects its input and hands it back is generic in the
    caller's type (``def __call__[T](self, value: T) -> T``), so a schema built on
    it does not erase what went in. Inside such a body the value is passed on
    through a local annotated ``typing.Any``, because the runtime check *is* the
    type check: ``strptime`` on a non-string, ``len`` on something unsized, and
    ``in`` on a non-container all raise, and the contract above turns that into an
    ``Invalid``. Narrowing the parameter instead would reject statically what the
    validator is there to reject at runtime. ``test_passthrough_typing.py`` finds
    every pass-through and enforces the signature.

    Carrying ``__probatio_safe__`` lets the compiler call the validator directly and
    skip the generic ``ValueError``-to-``Invalid`` guard it wraps arbitrary
    callables in. Set it only on a validator that genuinely upholds the contract;
    ``tests/validators/test_safe_contract.py`` fuzzes every built-in to enforce it.

    The promise covers the ``__call__`` probatio wrote, not a subclass's. A subclass
    that resolves to a ``__call__`` from outside the package, its own or one a mixin
    supplies, has promised nothing, so ``__init_subclass__`` withdraws the flag and
    the compiler wraps it in the generic guard like any other callable. A subclass
    that keeps probatio's ``__call__`` keeps the flag.
    """

    __probatio_safe__: bool = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Withdraw the safe flag when the class runs a ``__call__`` probatio did not write."""
        super().__init_subclass__(**kwargs)

        # Walk the MRO by hand: ``getattr(cls, "__call__")`` falls back to
        # ``type.__call__`` on a class without one (the abstract bases), which is not
        # a validator ``__call__`` at all.
        owner = next((base for base in cls.__mro__ if "__call__" in vars(base)), None)
        if owner is None:
            return

        # Judge by the class that defines ``__call__``, not by the function: an
        # override decorated with ``functools.wraps(Range.__call__)`` carries the
        # wrapped function's ``__module__`` and would pass for probatio's own.
        if not owner.__module__.startswith("probatio."):
            cls.__probatio_safe__ = False


class _ErrorFactory(Protocol):
    """Builds the error a validator raises, from its message and translation key."""

    def __call__(self, message: str | None, *, translation_key: str | None) -> Invalid:
        """Return the error for ``message``, or for the keyed default without one."""
        ...


def _error_factory(
    clsoverride: type[Invalid] | None, default: type[Invalid]
) -> _ErrorFactory:
    """Return what a validator calls to build its error: the override, else its default.

    voluptuous raises whatever class it is handed, so a plain ``Exception``
    subclass escapes the schema untouched and a ``ValueError`` turns into a
    generic "not a valid value". Neither is what the caller meant, and the
    second would break the safe-validator contract here, so anything that is
    not an ``Invalid`` subclass is rejected when the schema is built.

    An override that leaves construction to Probatio's error classes is called
    like them, so its message still renders from the catalog. One that brings
    its own ``__init__`` or ``__new__`` is called the way voluptuous calls it,
    with the message text as its only argument, and is given the translation
    key afterwards. Whatever that constructor raises is the caller's to see,
    so nothing here catches it.
    """
    if clsoverride is None:
        return default

    if not (isinstance(clsoverride, type) and issubclass(clsoverride, Invalid)):
        problem = "clsoverride must be a subclass of Invalid"
        raise SchemaError(problem)

    if _constructed_by_probatio(clsoverride):
        return clsoverride

    def build(message: str | None, *, translation_key: str | None) -> Invalid:
        """Build the override from the message text alone, like voluptuous."""
        if message is None and translation_key is not None:
            message = render(translation_key, None)

        error = clsoverride(message)
        if translation_key is not None and error.translation_key is None:
            # The constructor took the text only, so the key rides along here,
            # for a consumer that renders the message in its own language.
            error._translation_key = translation_key  # noqa: SLF001

        return error

    return build


def _constructed_by_probatio(cls: type) -> bool:
    """Whether ``cls`` leaves its construction to Probatio or to Python.

    Construction is ``__init__``, ``__new__`` and the metaclass's ``__call__``.

    Each is looked up the way Python finds it, by reading the class
    dictionaries along the MRO through ``type``'s own descriptors, so no hook
    of the class or of its metaclass runs. The first class that defines the
    method decides: one of Probatio's takes the keywords Probatio passes, and
    so does a built-in such as ``BaseException`` or ``type``. Any other class
    is the caller's.
    """
    # A metaclass with its own ``__call__`` decides how the class is called too.
    lookups = ((cls, "__init__"), (cls, "__new__"), (type(cls), "__call__"))
    for owner, name in lookups:
        # ``object`` and ``type`` define these, so some class along the MRO does.
        module = next(
            NAMESPACE_OF.__get__(klass).get("__module__")
            for klass in MRO_OF.__get__(owner)
            if name in NAMESPACE_OF.__get__(klass)
        )

        # A class statement always stores its module name as a string. A
        # built-in class stores none, or a descriptor (``type`` does), so
        # anything that is not a string marks one of Python's own. An exact
        # ``str``: a subclass could answer the comparison itself.
        ours = not isinstance(module, str) or (
            type(module) is str
            and (module == "probatio" or module.startswith("probatio."))
        )
        if not ours:
            return False

    return True
