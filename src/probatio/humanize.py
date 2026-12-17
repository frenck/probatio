"""Human-readable rendering of validation errors.

``humanize_error`` turns an ``Invalid`` (or a ``MultipleInvalid``) into a string
that names what went wrong, where in the data it happened, and the offending
value. The output shape and the ``MAX_VALIDATION_ERROR_ITEM_LENGTH`` constant
match voluptuous, because downstream code imports and relies on both.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from probatio._messages import safe_repr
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
        offending = safe_repr(_nested_getitem(data, validation_error.path))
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
