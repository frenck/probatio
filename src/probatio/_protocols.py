"""The duck-typed hooks the compiler reads off schema nodes, as typed callables.

A schema is built from arbitrary Python objects, so Probatio learns what a node can
do by asking it for an attribute (``getattr`` with a default) rather than by
``isinstance`` against its own classes. That keeps user objects able to opt in,
and keeps the compiler free of import cycles with the validators.

Each hook a node can carry is written down once here, as the ``typing.Protocol``
of the bound method the read returns: the read site annotates the local it lands
in, so the type checker checks every call through it. They are for the type
checker only: none is ``runtime_checkable``, nothing checks ``isinstance`` against
them, and the modules that use them import them under ``TYPE_CHECKING``.

The plain data attributes the engines read the same way (``checked_type``,
``is_float_tower``, ``__probatio_safe__``, and the rest) have no protocol: their
values are a ``type``, a ``bool``, or a ``str``, so a protocol would add a name
and check nothing. Their contracts are commented where they are read. The one
exception is :class:`EncodeAsHook`: it is public, so a user's own callable can
declare it and have a type checker hold the attribute to the contract.

The one runtime piece is :func:`child_schemas`, the single way to ask a node for
the schemas it wraps.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from probatio._engine import ExtraPolicy


class ChildSchemasHook(Protocol):
    """A validator's ``__probatio_child_schemas__``: the schemas it wraps.

    It returns the raw schemas the validator was given (not their compiled form),
    in the order it was given them. Every Probatio validator that holds sub-schemas
    defines it: ``All``, ``Any``, ``Union`` (with ``TaggedUnion`` and the
    ``And``/``Or``/``Switch`` aliases), ``SomeOf``, ``ExactSequence``,
    ``Unordered``, ``Maybe``, ``Msg``, and the JSON Schema decoder's ``_Not``,
    ``_WhenType``, ``_ContainsCount``, and ``_JsonPrefixItems``. A ``Schema`` does
    not: it is a compile boundary that resolves its own ``Self``.

    Private. Read only through :func:`child_schemas`, by
    ``_compile._schema_uses_self`` (is there a ``Self`` to record a root for) and
    ``_codegen._reaches_recursive_ref`` (can a mapping reach a decoded ``$ref``).
    """

    def __call__(self) -> tuple[Any, ...]:
        """Return the raw schemas this validator wraps."""
        ...


class NeedsExtraHook(Protocol):
    """A validator's ``__probatio_needs_extra__``: would another ``extra`` matter.

    True when a mapping is in reach of the enclosing schema's ``extra`` policy, so
    rebinding (see :class:`WithExtraHook`) would compile something differently.
    Defined by the combinators and ``Maybe``. Private. Read by
    ``_compile.compile_node``, which treats a node without it as needing the
    rebind, and by ``validators.combinators._branch_holds_mapping``, which lets a
    nested combinator or ``Maybe`` answer for itself.
    """

    def __call__(self) -> bool:
        """Whether a non-strict ``extra`` would reach a mapping in the children."""
        ...


class WithExtraHook(Protocol):
    """A validator's ``__probatio_with_extra__``: a copy compiled under ``extra``.

    voluptuous compiles a mapping nested in a combinator under the enclosing
    schema's ``extra``. Probatio's combinators compile their branches at
    construction with the strict default, so a ``Schema`` with another policy asks
    for a copy recompiled under it, leaving the shared instance alone. Defined by
    the combinators and ``Maybe``. Private. Read by ``_compile.compile_node``.
    """

    def __call__(self, extra: ExtraPolicy) -> Any:
        """Return a copy whose children are compiled under ``extra``."""
        ...


class SelfValidateHook(Protocol):
    """A type's ``__probatio_validate__``: validate a raw value into the type.

    A classmethod taking the raw value and returning the validated one, or raising.
    A type that has it compiles to a call of it instead of a bare ``isinstance``,
    the way an ``Enum`` coerces its value. Public: ADR-007 and the custom
    validators guide. Read by ``_compile._compile_type`` and by
    ``dataclass_schema._base_asserts_the_result``, both with ``getattr`` and both
    only when the value is callable. The codecs' ``_shared._validates_itself``
    looks for the name in the class dictionaries instead, so no metaclass hook
    runs there.
    """

    def __call__(self, value: Any) -> Any:
        """Return the validated form of ``value``, or raise ``Invalid``."""
        ...


class EncodeAsHook(Protocol):
    """A node's ``__probatio_encode_as__``: the schema the encoders render for it.

    Unlike the hooks above it is no method but an attribute, holding a
    Probatio schema (anything ``Schema()`` accepts). A callable the encoders
    cannot see into (a function, a closure, a validator instance) sets it to say
    what it validates to, and ``to_json_schema``, ``to_openapi`` and
    ``to_field_list`` then render that schema as if it were written in the
    node's place. ``None`` means no description. Public: ADR-019 and the JSON
    Schema guide.

    On an instance it may be a class attribute or a ``property``. On a class
    used as a schema only a value in the namespace of the class or one of its
    bases counts, and a ``property`` there (which is for the instances) does
    not. Read by ``codecs._describe.description_of``, once per node per encoder
    call; validation, compilation and the decoders never read it.

    Declared read-only, so a stored attribute and a read-only ``property`` both
    satisfy it: the encoders only ever read it.
    """

    @property
    def __probatio_encode_as__(self) -> Any:
        """Return the schema the encoders render in this node's place, or None."""
        ...


def child_schemas(node: object) -> tuple[Any, ...]:
    """Return the raw schemas ``node`` wraps, or ``()`` for a node that wraps none.

    The one way to ask a validator for its children (see
    :class:`ChildSchemasHook`). A mapping or a sequence is not asked: what counts
    as a child there (keys as well as values, a ``Remove`` element's schema) is
    each walker's own decision. A validator class used as a schema is a type
    check with no children; its hook is unbound.
    """
    hook: ChildSchemasHook | None = getattr(node, "__probatio_child_schemas__", None)
    if hook is None or isinstance(node, type):
        return ()

    return hook()
