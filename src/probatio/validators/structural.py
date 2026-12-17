"""Validators that wrap other validators or shape sequences."""

from __future__ import annotations

import copy
import typing

# Imported at runtime, not under TYPE_CHECKING: ``ExactSequence`` and ``Unordered``
# are public, so ``get_type_hints`` on their constructors must resolve it.
from collections.abc import Iterable  # noqa: TC003
from typing import TYPE_CHECKING

from probatio._engine import PREVENT_EXTRA
from probatio.error import (
    ExactSequenceInvalid,
    Invalid,
    MultipleInvalid,
    SchemaError,
    TypeInvalid,
    ValueInvalid,
)
from probatio.markers import UNDEFINED, Remove
from probatio.schema import Schema, Schemable
from probatio.validators._base import _SafeValidator
from probatio.validators.combinators import _branch_holds_mapping

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

    from probatio._engine import ExtraPolicy


class Sorted(_SafeValidator):
    """Require a sequence to be in ascending order, returning it unchanged."""

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __call__[T](self, value: T) -> T:
        """Return the value if it is sorted, else raise ValueInvalid.

        Iterating and comparing the items runs user code (``__iter__`` and the
        items' comparison dunders), which may raise anything: a non-iterable, an
        incomparable pair, a ``Decimal('NaN')``, or a hostile object. Any such
        failure is reported as a ValueInvalid, not a leaked exception.
        """
        # Handed on unnarrowed: T is the caller's type, iterating does the checking.
        items: typing.Any = value
        try:
            in_order = list(items) == sorted(items)
        except Exception as exc:
            raise ValueInvalid(
                self.msg, code="sorted", translation_key="value_not_sorted"
            ) from exc

        if not in_order:
            raise ValueInvalid(
                self.msg, code="sorted", translation_key="value_not_sorted"
            )

        return value


class ExactSequence(_SafeValidator):
    """Validate a fixed-length sequence, each position by its own schema."""

    def __init__(self, validators: Iterable[Schemable], msg: str | None = None) -> None:
        """Compile one schema per position and remember the count."""
        self.validators = list(validators)
        self.msg = msg
        self._schemas = [Schema(validator) for validator in self.validators]

    def __repr__(self) -> str:
        """Render as a constructor call, matching voluptuous."""
        return f"ExactSequence({self.validators!r})"

    def __probatio_child_schemas__(self) -> tuple[typing.Any, ...]:
        """Return the raw per-position schemas this wraps, for ``Self`` detection."""
        return tuple(self.validators)

    def __call__(self, value: typing.Any) -> typing.Any:
        """Validate each position, rebuilding the sequence of the same type."""
        if not isinstance(value, list | tuple) or len(value) != len(self._schemas):
            raise ExactSequenceInvalid(
                self.msg,
                translation_key="expected_sequence_of_items",
                placeholders={"count": len(self._schemas)},
            )

        result = []
        errors: list[Invalid] = []
        try:
            for index, (schema, item) in enumerate(
                zip(self._schemas, value, strict=True)
            ):
                try:
                    result.append(schema(item))
                except MultipleInvalid as exc:
                    # A compiled Schema always reports through MultipleInvalid, so a
                    # bare Invalid never reaches here.
                    # ``prepend`` reaches every wrapped error, and no loop variable is
                    # left pointing at the last one when this frame is done.
                    exc.prepend([index])
                    errors.extend(exc.errors)

            if errors:
                # A copy, so emptying the list below leaves ``args`` intact.
                raise MultipleInvalid(list(errors))

            # Rebuild the sequence as its own type. A namedtuple takes its fields
            # positionally (``Point(*result)``), not as a single iterable, so detect it
            # the way the sequence engine does rather than leak a TypeError. A list or
            # tuple subclass whose constructor is not ``(iterable)`` (a custom
            # ``__init__``/``__new__``) cannot be rebuilt that way, so fall back to the
            # plain base type rather than leak the TypeError its constructor raises.
            out_type = type(value)
            try:
                if issubclass(out_type, tuple) and hasattr(out_type, "_fields"):
                    return out_type(*result)
                return out_type(result)
            except TypeError:
                return list(result) if issubclass(out_type, list) else tuple(result)
        finally:
            # On every way out; see ``Invalid``.
            errors.clear()


class Unique(_SafeValidator):
    """Require the items of a collection to be distinct."""

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __repr__(self) -> str:
        """Render as ``Unique()``, leaving out the message as voluptuous does."""
        return "Unique()"

    @typing.overload
    def __call__[T: Collection[typing.Any]](self, value: T) -> T: ...

    @typing.overload
    def __call__[T](self, value: Iterator[T]) -> list[T]: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> typing.Any: ...

    def __call__(self, value: typing.Any) -> typing.Any:
        """Return the value if every item is unique, else raise Invalid.

        Items must be hashable (voluptuous builds a ``set`` to compare): an
        unhashable element is reported as a ``TypeInvalid``, not a leaked
        ``TypeError``. The duplicates are listed in the message, matching
        voluptuous.

        An unsized iterable (a generator) is materialized into a list first, so
        building the set does not consume it before the count, which would
        otherwise leak a ``TypeError`` from ``len`` on the exhausted iterable.
        """
        try:
            length = len(value)
        except Exception:  # noqa: BLE001 - __len__ is user code; may raise anything
            try:
                value = list(value)
            except Exception as exc:
                raise TypeInvalid(
                    self.msg,
                    translation_key="expected_collection",
                    placeholders={"detail": str(exc)},
                ) from exc
            length = len(value)

        try:
            unique = set(value)
        except Exception as exc:
            raise TypeInvalid(
                self.msg,
                translation_key="contains_unhashable_elements",
                placeholders={"detail": str(exc)},
            ) from exc

        if len(unique) != length:
            seen: set[typing.Any] = set()
            duplicates: set[typing.Any] = set()
            for item in value:
                if item in seen:
                    duplicates.add(item)
                else:
                    seen.add(item)
            raise ValueInvalid(
                self.msg,
                translation_key="contains_duplicate_items",
                placeholders={"items": list(duplicates)},
            )

        return value


class Set(_SafeValidator):
    """Convert an iterable into a set.

    JSON has no set type, so collections arrive as lists. ``Set`` turns one into
    a set, reporting a value that cannot become a set (an unhashable element) as
    a TypeInvalid rather than leaking the underlying error.
    """

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __repr__(self) -> str:
        """Render as ``Set()``, leaving out the message as voluptuous does."""
        return "Set()"

    @typing.overload
    def __call__[T](self, value: Iterable[T]) -> set[T]: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> set[typing.Any]: ...

    def __call__(self, value: typing.Any) -> typing.Any:
        """Return ``set(value)``, or raise TypeInvalid if it cannot be built."""
        try:
            return set(value)
        except Exception as exc:
            raise TypeInvalid(
                self.msg,
                translation_key="cannot_convert_to_set",
                placeholders={"detail": str(exc)},
            ) from exc


class Unordered(_SafeValidator):
    """Validate a sequence whose items may appear in any order.

    Each item must match one of the element validators, and each validator is
    consumed by at most one item, so ``Unordered([str, int])`` accepts a string
    and an int in either order. The sequence length must equal the validator
    count.
    """

    def __init__(
        self,
        validators: Iterable[Schemable],
        msg: str | None = None,
        **kwargs: typing.Any,
    ) -> None:
        """Compile one schema per validator, passing kwargs to each sub-schema."""
        self.validators = list(validators)
        self.msg = msg
        self._schemas = [Schema(validator, **kwargs) for validator in self.validators]

    def __repr__(self) -> str:
        """Render as a constructor call without the message, matching voluptuous."""
        return f"Unordered({self.validators!r})"

    def __probatio_child_schemas__(self) -> tuple[typing.Any, ...]:
        """Return the raw element schemas this wraps, for ``Self`` detection."""
        return tuple(self.validators)

    def __call__[T](self, value: T) -> T:
        """Match each item to an unused validator, in any order."""
        if not isinstance(value, list | tuple):
            raise Invalid(
                self.msg,
                translation_key="expected_sequence",
                placeholders={"expected": "sequence"},
            )
        if len(value) != len(self._schemas):
            raise Invalid(
                self.msg,
                translation_key="expected_sequence_of_items",
                placeholders={"count": len(self._schemas)},
            )

        consumed: set[int] = set()
        missing: list[tuple[int, typing.Any]] = []
        for index, item in enumerate(value):
            if not self._consume(item, consumed):
                missing.append((index, item))

        if len(missing) == 1:
            position, item = missing[0]
            raise Invalid(
                self.msg,
                translation_key="element_not_valid",
                placeholders={"position": position, "item": item},
            )
        if missing:
            raise MultipleInvalid(
                [
                    Invalid(
                        self.msg,
                        translation_key="element_not_valid",
                        placeholders={"position": position, "item": item},
                    )
                    for position, item in missing
                ],
            )

        return value

    def _consume(self, item: typing.Any, consumed: set[int]) -> bool:
        """Match an item to the first not-yet-used validator that accepts it."""
        for schema_index, schema in enumerate(self._schemas):
            if schema_index in consumed:
                continue
            try:
                schema(item)
            except Invalid:
                continue
            consumed.add(schema_index)
            return True
        return False


class _AsGiven:
    """Type marker for an ``EnsureList()`` with no item schema.

    Only type checkers read it: such an ``EnsureList`` hands each item back as it
    came in, so its call keeps the caller's element type rather than promising
    the type of a schema it does not have.
    """


# The item type an ``EnsureList`` promises. A bare ``EnsureList`` annotation means
# ``EnsureList[Any]``, as it did before the class took a type parameter. The
# default needs PEP 696, which ``typing.TypeVar`` only takes from Python 3.13, so
# checkers read the ``typing_extensions`` spelling, as ``Schema`` does.
if TYPE_CHECKING:
    from typing_extensions import TypeVar as _DefaultedTypeVar

    ItemT_co = _DefaultedTypeVar("ItemT_co", covariant=True, default=typing.Any)
else:
    ItemT_co = typing.TypeVar("ItemT_co", covariant=True)


# PEP 695 syntax takes no type parameter default before Python 3.13.
class EnsureList(_SafeValidator, typing.Generic[ItemT_co]):  # noqa: UP046
    """Wrap a value in a list so a scalar and a list are handled the same.

    It normalizes the common "one value or a list of them" config shape. ``None``
    becomes an empty list, and only a ``list`` counts as a list of items: a
    ``tuple`` or a ``set`` is one value like any other.

    Without an item schema it never fails: a list passes through unchanged and
    anything else is wrapped in a single-item list.

    With one, ``EnsureList(item)`` validates as well. A list validates like
    ``Schema([item])``, so an error carries the index of the failing item. A lone
    value validates like ``Schema(item)`` and comes back wrapped. Its error has no
    index, since the value was never in a list: the path points at the value as
    written. ``All(EnsureList(), [item])`` accepts the same values, but reports
    that error at ``[0]``, an index that does not exist in the input.

    A ``Self`` inside the item schema refers to the item schema, as it does in a
    ``Maybe``. A bare ``Self`` as the item has nothing to refer to and is a
    ``SchemaError``.

    A ``Remove`` item drops what it matches, as it does in a list schema:
    ``EnsureList(Remove(int))`` turns ``[1, 2]`` and ``1`` into ``[]``.
    """

    @typing.overload
    def __init__(self: EnsureList[_AsGiven]) -> None: ...

    @typing.overload
    def __init__(
        self,
        validator: type[ItemT_co] | Callable[[typing.Any], ItemT_co],
    ) -> None: ...

    @typing.overload
    def __init__(self: EnsureList[typing.Any], validator: Schemable) -> None: ...

    def __init__(self, validator: Schemable = UNDEFINED) -> None:
        """Compile the item schema, when there is one."""
        self.validator = validator
        self._item_schema: Schema | None = None
        self._list_schema: Schema | None = None
        self._removes = isinstance(validator, Remove)
        if validator is not UNDEFINED:
            self._build_schemas(extra=PREVENT_EXTRA)

    def _build_schemas(self, *, extra: ExtraPolicy) -> None:
        """Compile the item schema, and the list schema built around it.

        The list schema wraps the compiled item schema rather than the raw one,
        so both forms agree on what a ``Self`` inside refers to. A ``Remove`` is
        a marker only a list schema reads, so its schema is the item, and the
        list gets the marker back around it. A list schema compiles a ``Remove``
        element under the default policy whatever encloses it, so its item
        ignores ``extra`` here as well.
        """
        if isinstance(self.validator, Remove):
            item_schema = Schema(self.validator.schema)
            self._list_schema = Schema([Remove(item_schema)])
        else:
            item_schema = Schema(self.validator, extra=extra)
            self._list_schema = Schema([item_schema])
        self._item_schema = item_schema

    def __repr__(self) -> str:
        """Render as a constructor call when it holds an item schema."""
        if self.validator is UNDEFINED:
            return super().__repr__()

        return f"EnsureList({self.validator!r})"

    def __probatio_child_schemas__(self) -> tuple[typing.Any, ...]:
        """Return the item schema, if any, for ``Self`` detection."""
        if self.validator is UNDEFINED:
            return ()

        return (self.validator,)

    def __probatio_needs_extra__(self) -> bool:
        """Whether an enclosing schema's extra policy could reach a nested mapping."""
        if self.validator is UNDEFINED:
            return False

        # A ``Remove`` item keeps the default policy, so nothing reaches it.
        if isinstance(self.validator, Remove):
            return False

        return _branch_holds_mapping(self.validator)

    def __probatio_with_extra__(self, extra: ExtraPolicy) -> EnsureList[ItemT_co]:
        """Return a copy whose item schema is compiled under ``extra``.

        ``All(EnsureList(), [schema])`` hands the enclosing schema's extra policy
        on to a mapping in the item, so this form does the same, on a copy. The
        shared instance keeps the strict default.
        """
        clone = copy.copy(self)
        clone._build_schemas(extra=extra)  # noqa: SLF001

        return clone

    @typing.overload
    def __call__(self: EnsureList[_AsGiven], value: None) -> list[typing.Any]: ...

    @typing.overload
    def __call__[T](self: EnsureList[_AsGiven], value: list[T]) -> list[T]: ...

    @typing.overload
    def __call__[T](self: EnsureList[_AsGiven], value: list[T] | T) -> list[T]: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> list[ItemT_co]: ...

    def __call__(self, value: typing.Any) -> list[typing.Any]:
        """Return the value as a list, its items validated when there is a schema."""
        if value is None:
            return []

        # Both are set together; asking for both narrows them for type checkers.
        if self._item_schema is None or self._list_schema is None:
            return value if isinstance(value, list) else [value]

        if isinstance(value, list):
            validated: list[typing.Any] = self._list_schema(value)
            return validated

        item = self._item_schema(value)
        return [] if self._removes else [item]


class Maybe[T](_SafeValidator):
    """Allow ``None``, or otherwise validate against the wrapped validator.

    Generic in what the wrapped validator produces, so ``Maybe(Coerce(int))`` is a
    ``Maybe[int]`` whose call is typed ``int | None``. A schema that is not callable
    (a mapping, a list) says nothing about its output, and gives a ``Maybe[Any]``.
    """

    @typing.overload
    def __init__(
        self,
        validator: type[T] | Callable[[typing.Any], T],
        msg: str | None = None,
    ) -> None: ...

    @typing.overload
    def __init__(
        self: Maybe[typing.Any],
        validator: typing.Any,
        msg: str | None = None,
    ) -> None: ...

    def __init__(self, validator: typing.Any, msg: str | None = None) -> None:
        """Compile the wrapped validator."""
        self.validator = validator
        self.msg = msg
        self._schema = Schema(validator)

    def __repr__(self) -> str:
        """Render as a constructor call.

        Probatio's ``Maybe`` is a first-class validator, so it reads back as
        ``Maybe(...)``; voluptuous implements ``Maybe`` as an ``Any`` and reprs it
        as such.
        """
        return f"Maybe({self.validator!r}, msg={self.msg!r})"

    def __probatio_child_schemas__(self) -> tuple[typing.Any, ...]:
        """Return the single wrapped schema, for ``Self`` detection."""
        return (self.validator,)

    def __probatio_needs_extra__(self) -> bool:
        """Whether an enclosing schema's extra policy could reach a nested mapping."""
        return _branch_holds_mapping(self.validator)

    def __probatio_with_extra__(self, extra: ExtraPolicy) -> Maybe[T]:
        """Return a copy whose wrapped schema is compiled under ``extra``.

        voluptuous writes ``Maybe`` as an ``Any``, which hands the enclosing
        schema's extra policy on to a mapping inside it. This does the same, on a
        copy, so the shared instance keeps the strict default.
        """
        clone = copy.copy(self)
        clone._schema = Schema(self.validator, extra=extra)  # noqa: SLF001

        return clone

    def __call__(self, value: typing.Any) -> T | None:
        """Return None unchanged, else the validated value."""
        if value is None:
            return None

        try:
            validated: T = self._schema(value)
        except Invalid as exc:
            if self.msg is not None:
                # The text is the caller's; the key stays the wrapped schema's.
                raise Invalid(
                    self.msg,
                    translation_key=exc.translation_key,
                    placeholders=dict(exc.placeholders),
                ) from exc
            raise

        return validated


class Msg[T](_SafeValidator):
    """Wrap a validator and replace its failure message.

    Replacing the message does not change the value, so the wrapped validator's
    output type carries through: ``Msg(Coerce(int), "not a number")`` is a
    ``Msg[int]``. A schema that is not callable gives a ``Msg[Any]``.
    """

    @typing.overload
    def __init__(
        self,
        validator: type[T] | Callable[[typing.Any], T],
        msg: str,
        cls: type[Invalid] | None = None,
    ) -> None: ...

    @typing.overload
    def __init__(
        self: Msg[typing.Any],
        validator: typing.Any,
        msg: str,
        cls: type[Invalid] | None = None,
    ) -> None: ...

    def __init__(
        self,
        validator: typing.Any,
        msg: str,
        cls: type[Invalid] | None = None,
    ) -> None:
        """Compile the validator and remember the replacement message and class."""
        self.validator = validator
        self.msg = msg
        self.cls = cls
        # Named ``schema`` as in voluptuous, where code reads it and may replace
        # it. Validation calls whatever it holds, so a replacement takes effect.
        self.schema: typing.Any = Schema(validator)

    @property
    def _schema(self) -> typing.Any:
        """Return the wrapped schema as given, which voluptuous keeps here."""
        return self.validator

    def __repr__(self) -> str:
        """Render as a constructor call, matching voluptuous.

        voluptuous formats each part with ``str``, so the message is unquoted and
        a wrapped ``Schema`` shows as its contents.
        """
        return f"Msg({self.validator}, {self.msg}, cls={self.cls})"

    def __probatio_child_schemas__(self) -> tuple[typing.Any, ...]:
        """Return the single wrapped schema, for ``Self`` detection."""
        return (self.validator,)

    def __call__(self, value: typing.Any) -> T:
        """Validate, re-raising any failure with the replacement message."""
        try:
            validated: T = self.schema(value)
        except Invalid as exc:
            error_cls = self.cls or Invalid
            raise error_cls(self.msg) from exc

        return validated


def _require_sequence(value: typing.Any, msg: str | None) -> None:
    """Raise ValueInvalid unless the value is a list or tuple.

    The collection shapers work on a list or tuple, not a bare string (which would
    split character by character) or a scalar. Shared so they agree on what counts.
    """
    if not isinstance(value, list | tuple):
        raise ValueInvalid(
            msg,
            translation_key="expected_sequence",
            placeholders={"expected": "sequence"},
        )


class Split(_SafeValidator):
    """Split a delimited string into a list.

    ``Split(",")`` turns ``"a, b ,c"`` into ``["a", "b", "c"]``: each piece is
    stripped and empty pieces dropped by default, the common shape for a
    comma-separated config value. Pass ``strip=False`` or ``drop_empty=False`` to keep
    whitespace or empty pieces. A non-string is rejected.
    """

    def __init__(
        self,
        sep: str = ",",
        *,
        strip: bool = True,
        drop_empty: bool = True,
        msg: str | None = None,
    ) -> None:
        """Store the separator; reject a non-string or empty separator at build time."""
        if not isinstance(sep, str) or sep == "":
            message = "Split separator must be a non-empty string"
            raise SchemaError(message)
        self.sep = sep
        self.strip = strip
        self.drop_empty = drop_empty
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call showing the separator and options."""
        return (
            f"Split(sep={self.sep!r}, strip={self.strip!r}, "
            f"drop_empty={self.drop_empty!r})"
        )

    def __call__(self, value: typing.Any) -> list[str]:
        """Return the string split into a list, else raise ValueInvalid."""
        if not isinstance(value, str):
            raise ValueInvalid(self.msg, translation_key="expected_string")
        parts = value.split(self.sep)
        if self.strip:
            parts = [part.strip() for part in parts]
        if self.drop_empty:
            parts = [part for part in parts if part]
        return parts


class Join(_SafeValidator):
    """Join a sequence into a delimited string, the inverse of ``Split``.

    ``Join(",")`` turns ``[1, 2, 3]`` into ``"1,2,3"``, converting each element to a
    string. A value that is not a list or tuple is rejected, so a bare string is not
    joined character by character.
    """

    def __init__(self, sep: str = ",", *, msg: str | None = None) -> None:
        """Store the separator; reject a non-string separator at build time."""
        if not isinstance(sep, str):
            message = "Join separator must be a string"
            raise SchemaError(message)
        self.sep = sep
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call showing the separator."""
        return f"Join({self.sep!r})"

    def __call__(self, value: typing.Any) -> str:
        """Return the sequence joined into a string, else raise ValueInvalid."""
        _require_sequence(value, self.msg)
        return self.sep.join(str(item) for item in value)


class Sort(_SafeValidator):
    """Sort a sequence into ascending order, returning a new list.

    ``Sort()`` orders the items; pass ``reverse=True`` for descending. Unlike
    ``Sorted``, which validates order and returns the value unchanged, this reorders.
    A value that is not a list or tuple, or whose items cannot be ordered, is
    rejected.
    """

    def __init__(self, *, reverse: bool = False, msg: str | None = None) -> None:
        """Store the sort direction."""
        self.reverse = reverse
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call showing the direction."""
        return f"Sort(reverse={self.reverse!r})"

    @typing.overload
    def __call__[T](self, value: list[T] | tuple[T, ...]) -> list[T]: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> list[typing.Any]: ...

    def __call__(self, value: typing.Any) -> list[typing.Any]:
        """Return the sorted sequence, else raise ValueInvalid."""
        _require_sequence(value, self.msg)
        try:
            return sorted(value, reverse=self.reverse)
        except Exception as exc:
            # Incomparable items (``[1, "a"]``) raise TypeError; a hostile comparison
            # raises worse. Contain either as Invalid rather than leak it.
            raise ValueInvalid(
                self.msg, translation_key="invalid_value_or_type"
            ) from exc


class Dedupe(_SafeValidator):
    """Remove duplicate items from a sequence, keeping first-seen order.

    ``Dedupe()`` turns ``[1, 2, 1, 3]`` into ``[1, 2, 3]``. Unlike ``Unique``, which
    validates distinctness and returns the value unchanged, this drops the repeats. A
    value that is not a list or tuple, or with an unhashable item, is rejected.
    """

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call."""
        return "Dedupe()"

    @typing.overload
    def __call__[T](self, value: list[T] | tuple[T, ...]) -> list[T]: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> list[typing.Any]: ...

    def __call__(self, value: typing.Any) -> list[typing.Any]:
        """Return the sequence without duplicates, else raise ValueInvalid."""
        _require_sequence(value, self.msg)
        try:
            return list(dict.fromkeys(value))
        except Exception as exc:
            # An unhashable item raises TypeError; a hostile ``__eq__``/``__hash__``
            # raises worse. Contain either as Invalid rather than leak it.
            raise ValueInvalid(
                self.msg, translation_key="invalid_value_or_type"
            ) from exc


class First(_SafeValidator):
    """Return the first item of a sequence.

    ``First()`` picks ``value[0]``, handy when a source returns a one-element list. A
    value that is not a list or tuple, or an empty one, is rejected.
    """

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call."""
        return "First()"

    @typing.overload
    def __call__[T](self, value: list[T] | tuple[T, ...]) -> T: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> typing.Any: ...

    def __call__(self, value: typing.Any) -> typing.Any:
        """Return the first item, else raise ValueInvalid."""
        _require_sequence(value, self.msg)
        if not value:
            raise ValueInvalid(self.msg, translation_key="value_not_empty")
        return value[0]


class Last(_SafeValidator):
    """Return the last item of a sequence.

    ``Last()`` picks ``value[-1]``. A value that is not a list or tuple, or an empty
    one, is rejected.
    """

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call."""
        return "Last()"

    @typing.overload
    def __call__[T](self, value: list[T] | tuple[T, ...]) -> T: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> typing.Any: ...

    def __call__(self, value: typing.Any) -> typing.Any:
        """Return the last item, else raise ValueInvalid."""
        _require_sequence(value, self.msg)
        if not value:
            raise ValueInvalid(self.msg, translation_key="value_not_empty")
        return value[-1]


class Without(_SafeValidator):
    """Drop every item equal to one of the given values, returning a new list.

    ``Without(None, 0)`` removes each ``None`` and ``0`` from a list, for pruning
    sentinels and placeholders (``Without(None)`` alone drops the ``None`` holes). A
    value that is not a list or tuple is rejected.
    """

    def __init__(self, *values: typing.Any, msg: str | None = None) -> None:
        """Store the values to drop."""
        self.values = values
        self.msg = msg

    def __repr__(self) -> str:
        """Render as a constructor call showing the dropped values."""
        body = ", ".join(repr(value) for value in self.values)
        return f"Without({body})"

    @typing.overload
    def __call__[T](self, value: list[T] | tuple[T, ...]) -> list[T]: ...

    @typing.overload
    def __call__(self, value: typing.Any) -> list[typing.Any]: ...

    def __call__(self, value: typing.Any) -> list[typing.Any]:
        """Return the sequence without the listed values, else raise ValueInvalid."""
        _require_sequence(value, self.msg)
        try:
            return [item for item in value if item not in self.values]
        except Exception as exc:
            # ``in`` calls each item's ``__eq__``, which may raise (a signaling
            # ``Decimal``, a hostile object). Contain it as Invalid rather than leak.
            raise ValueInvalid(
                self.msg, translation_key="invalid_value_or_type"
            ) from exc
