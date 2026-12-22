"""Human-readable rendering of validation errors.

``humanize_error`` turns an ``Invalid`` (or a ``MultipleInvalid``) into a string
that names what went wrong, where in the data it happened, and the offending
value. The output shape and the ``MAX_VALIDATION_ERROR_ITEM_LENGTH`` constant
match voluptuous, because downstream code imports and relies on both.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from probatio._messages import _MAX_REBUILT_DEPTH, safe_repr
from probatio.error import Error, Invalid, MultipleInvalid
from probatio.markers import VirtualPathComponent

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from probatio.error import Location
    from probatio.schema import Schema

MAX_VALIDATION_ERROR_ITEM_LENGTH = 500

# Shown in place of the offending value for a ``Secret`` failure, so the raw
# (pre-validation) secret never reaches an error message or a log.
_REDACTED = "<redacted>"


def _nested_getitem(data: Any, path: list[Any]) -> Any:
    """Follow ``path`` into ``data``, returning None if it cannot be reached.

    A group segment (an ``Exclusive`` or ``Inclusive`` group name) names no key
    in the data, so it reaches nothing: looking it up would find the value of a
    real key that happens to share the group's name. Nor is the mapping holding
    the group shown in its place, because that prints every sibling's value,
    a ``Secret`` one included.
    """
    for item in path:
        if isinstance(item, VirtualPathComponent):
            return None
        try:
            data = data[item]
        except (KeyError, IndexError, TypeError):
            return None
    return data


def _marked_items(
    value: Mapping[Any, Any], secret_keys: frozenset[Any]
) -> list[tuple[Any, Any, bool]] | None:
    """Return a mapping's items, each with whether its key is a secret one.

    A plain dict is read through its own method, as ``safe_repr`` does; any other
    mapping only has its own ``items`` to offer. Asking whether a key is secret
    runs that key's ``__hash__`` and ``__eq__``. When any of it raises there is
    no telling which values are secret, and the answer is ``None``: the caller
    shows none of the mapping.
    """
    try:
        if isinstance(value, dict):
            items = list(dict.items(value))
        else:
            items = list(value.items())

        return [(key, item, key in secret_keys) for key, item in items]
    except Exception:  # noqa: BLE001 - a caller's items() or key may raise anything
        return None


def _masked_repr(
    value: Any, secret_keys: frozenset[Any], _inside: frozenset[int] = frozenset()
) -> str | None:
    """Render ``value`` with whatever sits under ``secret_keys`` as ``<redacted>``.

    Returns ``None`` when nothing inside ``value`` sits under a secret key, so the
    caller renders it with ``safe_repr`` exactly as before.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        masked = _masked_dataclass(value, secret_keys, _inside)
        if masked is not None:
            return masked

    # Also for a dataclass that is a mapping or a sequence as well: its fields
    # held no secret, but what it contains may.
    return _masked_container(value, secret_keys, _inside)


def _masked_dataclass(
    value: Any, secret_keys: frozenset[Any], inside: frozenset[int]
) -> str | None:
    """Redact a dataclass instance that holds a secret, whole.

    A dataclass schema passes an instance that was built already, and its
    ``repr`` prints every field. The instance holds a secret when a field goes
    by a secret key, or holds something that does. It is not rendered field by
    field: its ``repr`` is its own, so the whole of it reads ``<redacted>``. So
    does one that cannot be read, or that sits past the depth cap, where there
    is no telling.
    """
    if id(value) in inside:
        return None  # Its fields are being read further up.
    if len(inside) >= _MAX_REBUILT_DEPTH:
        return _REDACTED

    within = inside | {id(value)}
    try:
        for field in dataclasses.fields(value):
            if field.name in secret_keys:
                return _REDACTED

            held = getattr(value, field.name)
            if _masked_repr(held, secret_keys, within) is not None:
                return _REDACTED
    except Exception:  # noqa: BLE001 - a caller's attribute may raise anything
        return _REDACTED

    return None


def _masked_container(  # noqa: PLR0911 - one return per value shape
    value: Any, secret_keys: frozenset[Any], _inside: frozenset[int]
) -> str | None:
    """Render a container with the values under ``secret_keys`` as ``<redacted>``.

    Only mappings, lists, and tuples are entered, the shapes a schema's data
    takes. Like ``safe_repr``, a container holding itself reads ``...`` and one
    nested past ``_MAX_REBUILT_DEPTH`` reads as its type's name. Neither is
    handed back to ``safe_repr``: a cycle leads back to the container holding
    the secret, and past the cap there is no telling whether one is down there.
    """
    if not isinstance(value, Mapping | list | tuple):
        return None
    if id(value) in _inside:
        return "..."
    if len(_inside) >= _MAX_REBUILT_DEPTH:
        return f"<{type(value).__name__}>"

    inside = _inside | {id(value)}
    if isinstance(value, Mapping):
        items = _marked_items(value, secret_keys)
        if items is None:
            return _REDACTED

        masked = [
            _REDACTED if is_secret else _masked_repr(item, secret_keys, inside)
            for _, item, is_secret in items
        ]
        if all(text is None for text in masked):
            return None

        pairs = (
            f"{safe_repr(key)}: {safe_repr(item) if text is None else text}"
            for (key, item, _), text in zip(items, masked, strict=True)
        )
        return "{" + ", ".join(pairs) + "}"

    if isinstance(value, list):
        elements = list(list.__iter__(value))
    else:
        elements = list(tuple.__iter__(value))

    masked = [_masked_repr(item, secret_keys, inside) for item in elements]
    if all(text is None for text in masked):
        return None

    rendered = [
        safe_repr(item) if text is None else text
        for item, text in zip(elements, masked, strict=True)
    ]
    if isinstance(value, list):
        return "[" + ", ".join(rendered) + "]"
    return "(" + ", ".join(rendered) + ("," if len(rendered) == 1 else "") + ")"


def humanize_error(
    data: Any,
    validation_error: Invalid,
    max_sub_error_length: int = MAX_VALIDATION_ERROR_ITEM_LENGTH,
    *,
    locator: Callable[[Sequence[Any]], Location | None] | None = None,
) -> str:
    """Render a validation error against ``data`` as a human-readable string.

    ``locator`` is an optional callable that maps an error's ``path`` to a
    ``Location`` (or ``None``); when given, each error line gains the source
    location it points at. Supply one that tracks where each value came from (a
    location-aware loader, for example) to turn a validation failure into a
    ``file:line:column`` a user can jump to.
    """
    if isinstance(validation_error, MultipleInvalid):
        return "\n".join(
            sorted(
                humanize_error(data, sub_error, max_sub_error_length, locator=locator)
                for sub_error in validation_error.errors
            ),
        )

    if validation_error.secret:
        # This error is under a ``Secret`` key, so the offending value is a
        # credential. The error itself was scrubbed when it was marked; the value
        # is read from ``data`` here, so it is left unread and redacted instead.
        offending = _REDACTED
    else:
        value = _nested_getitem(data, validation_error.path)
        # An error on a container that holds a secret key (a cross-field check,
        # a length on the parent) is not itself secret, but printing the
        # container would print the secret with it.
        secret_keys = validation_error._secret_keys  # noqa: SLF001
        masked = _masked_repr(value, secret_keys) if secret_keys else None
        offending = safe_repr(value) if masked is None else masked
        if len(offending) > max_sub_error_length:
            offending = offending[: max_sub_error_length - 3] + "..."

    message = f"{validation_error}. Got {offending}"

    if locator is not None:
        location = locator(validation_error.path)
        if location is not None:
            message = f"{message} (at {location})"

    return message


def validate_with_humanized_errors(
    data: Any,
    schema: Schema,
    max_sub_error_length: int = MAX_VALIDATION_ERROR_ITEM_LENGTH,
) -> Any:
    """Validate ``data``, raising ``Error`` with a humanized message on failure."""
    try:
        return schema(data)
    except (Invalid, MultipleInvalid) as exc:
        raise Error(humanize_error(data, exc, max_sub_error_length)) from exc
