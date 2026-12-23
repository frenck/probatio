"""Human-readable rendering of validation errors.

``humanize_error`` turns an ``Invalid`` (or a ``MultipleInvalid``) into a string
that names what went wrong, where in the data it happened, and the offending
value. The output shape and the ``MAX_VALIDATION_ERROR_ITEM_LENGTH`` constant
match voluptuous, because downstream code imports and relies on both.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Mapping, MappingView
from itertools import islice
from typing import TYPE_CHECKING, Any

from probatio._messages import _INPUT_PLACEHOLDERS, _MAX_REBUILT_DEPTH, safe_repr
from probatio.error import (
    Error,
    ExtraKeysInvalid,
    Invalid,
    MultipleInvalid,
    leaf_errors,
)
from probatio.markers import VirtualPathComponent

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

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


# How many values one search for secrets may visit. A value shared by many
# containers is visited through each of them, so a small crafted structure can
# hold far more paths than values; past this the printout reads ``<redacted>``.
# An ordinary payload of this size is cut to a few hundred characters anyway.
_MAX_MASKED_VALUES = 100_000

# The types whose values hold nothing by attribute: only what they contain.
_SCALAR_TYPES = (str, bytes, int, float, bool)
_PLAIN_TYPES = (dict, list, tuple, set, frozenset, *_SCALAR_TYPES)


def _is_plain(value: Any) -> bool:
    """Whether ``value`` is of a builtin type that holds nothing by attribute.

    Asked by identity: looking the type up in a set would hash it, and a
    metaclass may refuse that, or answer with code of its own.
    """
    kind = type(value)
    return value is None or any(kind is plain for plain in _PLAIN_TYPES)


def _passes_a_secret_key(path: Sequence[Any], secret_keys: frozenset[Any]) -> bool:
    """Whether an error's path goes through a key the schema marks secret.

    The value at the end of such a path is the secret, or a part of it.
    """
    if not secret_keys:
        return False

    for segment in path:
        try:
            if segment in secret_keys:
                return True
        except Exception:  # noqa: BLE001 - a caller's segment may raise anything
            # A path a validator built itself may hold anything. One that is
            # unhashable, or whose own hash or comparison raises, cannot be
            # told from a secret key, and a mapping of the caller's may still
            # look it up.
            return True

    return False


def _misspells_a_secret_key(error: Invalid, secret_keys: frozenset[Any]) -> bool:
    """Whether a rejected key is a near miss of a key the schema marks secret.

    ``passwrd`` is not a key of the schema, so nothing marks the error under
    it, yet the value there is the password. The error's own hint tells: it is
    a near miss when "did you mean ...?" would name a secret key.

    The hint is matched on the plain text of each key, so the secret keys are
    read the same way: a key that is a ``str`` subclass is compared by its
    characters, and its own ``__eq__`` and ``__hash__`` never run.
    """
    if not secret_keys or not isinstance(error, ExtraKeysInvalid):
        return False

    # Asked first: most rejected keys have no hint, one past the hint limit
    # among them, and then the secret keys need no reading at all.
    candidates = error.candidates
    if not candidates:
        return False

    secret_names = {
        str.__str__(key) for key in secret_keys if issubclass(type(key), str)
    }
    return any(candidate in secret_names for candidate in candidates)


def _masked_repr(
    value: Any, secret_keys: frozenset[Any], _inside: frozenset[int], budget: list[int]
) -> str | None:
    """Render ``value`` with whatever sits under ``secret_keys`` as ``<redacted>``.

    Returns ``None`` when nothing inside ``value`` sits under a secret key, so the
    caller renders it with ``safe_repr`` exactly as before. ``budget`` holds the
    values the whole search may still visit (see ``_MAX_MASKED_VALUES``): once
    it runs out there is no telling what is left, and the answer is
    ``<redacted>``.
    """
    # Every value is charged, so a wide list reached many times runs the
    # budget down as fast as it is read. A plain scalar holds nothing whatever
    # is left of it: a mapping's keys are mostly these, asked after its values.
    budget[0] -= 1
    kind = type(value)
    if value is None or any(kind is scalar for scalar in _SCALAR_TYPES):
        return None
    if budget[0] < 0:
        return _REDACTED

    if not _is_plain(value) and not isinstance(value, type):
        masked = _masked_object(value, secret_keys, _inside, budget)
        if masked is not None:
            return masked

    if isinstance(value, set | frozenset):
        return _masked_set(value, secret_keys, _inside, budget)

    # Also for an object that is a mapping or a sequence as well: its
    # attributes held no secret, but what it contains may.
    return _masked_container(value, secret_keys, _inside, budget)


def _masked_object(
    value: Any, secret_keys: frozenset[Any], inside: frozenset[int], budget: list[int]
) -> str | None:
    """Redact an object that holds a secret by attribute, whole.

    ``Object`` validates attributes and a dataclass schema passes an instance
    that was built already, and the ``repr`` of either prints what it holds.
    The object holds a secret when an attribute goes by a secret key, or when
    one of its attributes holds a secret further down. Its ``repr`` is its own,
    so it is not rendered piece by piece: the whole of it reads ``<redacted>``.
    So does one that cannot be read, or one past the depth cap, where there is
    no telling.
    """
    try:
        if any(isinstance(key, str) and hasattr(value, key) for key in secret_keys):
            return _REDACTED

        if id(value) in inside:
            return None  # Its attributes are being read further up.

        return _masked_attributes(value, secret_keys, inside, budget)
    except Exception:  # noqa: BLE001 - a caller's attribute may raise anything
        return _REDACTED


def _masked_attributes(
    value: Any, secret_keys: frozenset[Any], inside: frozenset[int], budget: list[int]
) -> str | None:
    """Redact an object when something it holds by attribute holds a secret.

    What it holds is read from its dataclass fields and its instance ``__dict__``.
    An attribute kept anywhere else (a slot on a class that is no dataclass, a
    property) is not found: only its name is checked, by ``_masked_object``.
    A collection that is no mapping, list, tuple, or set (a ``deque``) holds
    its members the same way, and its ``repr`` prints them. So does a view of
    a mapping, which is judged by the mapping it is of.
    """
    found: list[Any] = []
    if dataclasses.is_dataclass(value):
        found.extend(getattr(value, field.name) for field in dataclasses.fields(value))

    namespace = getattr(value, "__dict__", None)
    if type(namespace) is dict:
        found.extend(dict.values(namespace))

    if isinstance(value, MappingView):
        # A view prints what its mapping holds, without the keys that say
        # which of it is secret (``dict_values(['hunter2'])``). The mapping
        # itself is read in its place; a view that does not say which mapping
        # it is of cannot be judged.
        viewed = getattr(value, "mapping", None)
        if not isinstance(viewed, Mapping):
            return _REDACTED

        found.append(viewed)
    else:
        members = _members(value, budget)
        if len(members) > max(budget[0], 0):
            # More than the search may still visit: the rest stays unread, and
            # a secret may be in it.
            return _REDACTED

        found.extend(members)

    # An ordinary dataclass keeps its fields in its ``__dict__`` too. Each is
    # read once: read twice at every level, a chain of them doubles the work
    # with each step down.
    held = list({id(item): item for item in found}.values())
    if not held:
        return None
    if len(inside) >= _MAX_REBUILT_DEPTH:
        return _REDACTED

    within = inside | {id(value)}
    if any(
        _masked_repr(item, secret_keys, within, budget) is not None for item in held
    ):
        return _REDACTED
    return None


def _members(value: Any, budget: list[int]) -> list[Any]:
    """Return what a collection ``_masked_repr`` does not enter itself holds.

    A ``deque`` prints its members in its ``repr``. The shapes
    left out here (mappings, lists, tuples, sets) are entered by
    ``_masked_repr``, which keeps what is not secret in them readable, and a
    ``range`` or a string holds nothing a schema could mark.

    No more members are read than the search may still visit, and one more:
    a collection longer than that runs the budget out, which redacts it, and
    reading all of a huge one first would cost the memory the budget saves.
    """
    if not isinstance(value, Collection) or isinstance(
        value,
        Mapping | list | tuple | set | frozenset | str | bytes | bytearray | range,
    ):
        return []

    return list(islice(value, max(budget[0], 0) + 1))


def _masked_set(
    value: set[Any] | frozenset[Any],
    secret_keys: frozenset[Any],
    inside: frozenset[int],
    budget: list[int],
) -> str | None:
    """Redact a set that holds a secret, whole; its members have no order to keep.

    Like a dataclass past the depth cap, one nested too deep to read is redacted.
    """
    if len(inside) >= _MAX_REBUILT_DEPTH:
        return _REDACTED

    if isinstance(value, set):
        members = list(set.__iter__(value))
    else:
        members = list(frozenset.__iter__(value))

    within = inside | {id(value)}
    if any(
        _masked_repr(member, secret_keys, within, budget) is not None
        for member in members
    ):
        return _REDACTED
    return None


def _masked_container(  # noqa: PLR0911 - one return per value shape
    value: Any, secret_keys: frozenset[Any], _inside: frozenset[int], budget: list[int]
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
            _REDACTED if is_secret else _masked_repr(item, secret_keys, inside, budget)
            for _, item, is_secret in items
        ]
        # A key is a value too, and may be an object that holds a secret.
        masked_keys = [
            _masked_repr(key, secret_keys, inside, budget) for key, _, _ in items
        ]
        if all(text is None for text in [*masked, *masked_keys]):
            return None

        pairs = (
            f"{safe_repr(key) if key_text is None else key_text}: "
            f"{safe_repr(item) if text is None else text}"
            for (key, item, _), text, key_text in zip(
                items, masked, masked_keys, strict=True
            )
        )
        return "{" + ", ".join(pairs) + "}"

    if isinstance(value, list):
        elements = list(list.__iter__(value))
    else:
        elements = list(tuple.__iter__(value))

    masked = [_masked_repr(item, secret_keys, inside, budget) for item in elements]
    if all(text is None for text in masked):
        return None

    rendered = [
        safe_repr(item) if text is None else text
        for item, text in zip(elements, masked, strict=True)
    ]
    if isinstance(value, list):
        return "[" + ", ".join(rendered) + "]"
    return "(" + ", ".join(rendered) + ("," if len(rendered) == 1 else "") + ")"


class _Masked:
    """A value quoted from the input, with what sat under a secret key redacted.

    It stands in for the value in an error's ``placeholders``, and reads as the
    masked text wherever the value would have been printed: in the message, and
    in ``as_dict()``. ``secret_keys`` are the keys it was masked for: the value
    itself is gone, so it cannot be masked again for more.
    """

    __slots__ = ("secret_keys", "text")

    def __init__(self, text: str, secret_keys: frozenset[Any]) -> None:
        """Keep the masked text and the keys it was masked for."""
        self.text = text
        self.secret_keys = secret_keys

    def __repr__(self) -> str:
        """Render as the masked text, which ``str`` gives as well."""
        return self.text


def _stand_in(value: Any, secret_keys: frozenset[Any], budget: list[int]) -> Any:
    """Return ``value``, or what stands in for it when it holds a secret."""
    if type(value) is _Masked:
        # A schema nested in this one masked it already, for its own keys. The
        # text left of it cannot be searched for the keys this schema adds, so
        # unless there are none, all of it goes.
        if secret_keys <= value.secret_keys:
            return value

        return _Masked(_REDACTED, secret_keys)

    try:
        masked = _masked_repr(value, secret_keys, frozenset(), budget)
    except Exception:  # noqa: BLE001 - a caller's object may raise anything
        # Unread, it may hold the secret (see ``humanize_error``).
        masked = _REDACTED

    return value if masked is None else _Masked(masked, secret_keys)


def raised_under_a_secret_key(error: Invalid, secret_keys: frozenset[Any]) -> bool:
    """Whether the error, or one it was raised from, has a path that passes a secret key.

    ``All`` with a ``msg`` raises an error of its own from the one that failed,
    with that one's placeholders and without its path. Which of the two
    carries the path depends on where a validator prepended it, so both tell.
    """
    pending = [error]
    passed: set[int] = set()
    while pending:
        each = pending.pop()
        if id(each) in passed:
            continue
        passed.add(id(each))

        if _passes_a_secret_key(each.path, secret_keys):
            return True

        pending.extend(
            chained
            for chained in (each.__cause__, each.__context__)
            if isinstance(chained, Invalid)
        )

    return False


def mask_quoted_input(
    error: Invalid, secret_keys: frozenset[Any], *, whole: bool
) -> None:
    """Mask the secrets in the piece of the input an error's message quotes.

    ``Unique`` lists the duplicates it found and ``Unordered`` names the item it
    could not place. Either may be a mapping with a secret key in it, raised on
    the sequence around it, so the engine never marked the error secret. The
    quoted value is swapped for its masked text in ``placeholders``, which is
    what the message and ``as_dict()`` are rendered from.

    ``whole`` says the error sits under a secret key (see
    ``raised_under_a_secret_key``): it quotes the secret itself, or a piece of
    it, and the quote is redacted whole.
    """
    quoted, _ = _INPUT_PLACEHOLDERS.get(error.translation_key or "", (None, None))
    if quoted is None:
        return

    placeholders = error.placeholders
    if quoted not in placeholders:
        return

    value = placeholders[quoted]
    budget = [_MAX_MASKED_VALUES]
    if whole:
        placeholders[quoted] = _Masked(_REDACTED, secret_keys)
    elif quoted == "items" and type(value) is list:
        # Kept a list, each duplicate masked on its own, so the message still
        # lists them one by one.
        placeholders[quoted] = [_stand_in(item, secret_keys, budget) for item in value]
    else:
        placeholders[quoted] = _stand_in(value, secret_keys, budget)

    # A catalog message that was read already quotes the value as it was, and
    # renders again from the masked one. A validator's own ``msg`` is kept: it
    # is the schema author's text.
    if error._error_message is None:  # noqa: SLF001
        error.args = (None,)


def join_again(errors: Iterable[Invalid], _joined: set[int] | None = None) -> None:
    """Write the messages ``SomeOf`` joined from its branch messages once more.

    Called once every error of a failed validation is masked, the branch errors
    among them: the text ``SomeOf`` joined while it validated quotes them as
    they were. A branch that is a joined error itself goes first.
    """
    joined = set() if _joined is None else _joined
    for error in errors:
        branches = error._joined  # noqa: SLF001
        if branches is None or id(error) in joined:
            continue
        joined.add(id(error))

        join_again(leaf_errors(branches), joined)
        message = ", ".join(str(branch) for branch in branches)
        error.args = (message,)
        error._error_message = message  # noqa: SLF001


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

    secret_keys = validation_error._secret_keys  # noqa: SLF001
    if (
        validation_error.secret
        or _passes_a_secret_key(validation_error.path, secret_keys)
        or _misspells_a_secret_key(validation_error, secret_keys)
    ):
        # This error is under a ``Secret`` key, so the offending value is a
        # credential. The error itself was scrubbed when it was marked; the value
        # is read from ``data`` here, so it is left unread and redacted instead.
        # An error the mapping engine did not raise (a sibling in an ``All``
        # that reports a path of its own) carries no mark, only the path.
        # A key one typo away from a secret key holds the secret all the same.
        offending = _REDACTED
    else:
        value = _nested_getitem(data, validation_error.path)
        # An error on a container that holds a secret key (a cross-field check,
        # a length on the parent) is not itself secret, but printing the
        # container would print the secret with it.
        masked = None
        if secret_keys:
            budget = [_MAX_MASKED_VALUES]
            try:
                masked = _masked_repr(value, secret_keys, frozenset(), budget)
            except Exception:  # noqa: BLE001 - a caller's object may raise anything
                # Reading a value means asking it what it is, and an object
                # may refuse even that. Unread, it may hold the secret.
                masked = _REDACTED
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
