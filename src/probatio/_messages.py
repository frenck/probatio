"""The English message catalog: one template per translation key.

Every default error message the built-in validators produce lives here, keyed
by the error's ``translation_key``. A raise site passes the key and the
placeholders; the message text is rendered from the template lazily, on the
first read of ``msg`` / ``error_message`` / ``str(error)``, so an error that
is built and discarded (a miss inside a combinator branch) never pays for
string formatting.

The keys are public API (ADR-015): a consumer branches on them to render its
own messages or translations, so renaming or removing one is a breaking
change. The templates are ``str.format`` style, dumb data on purpose. This
catalog is English and stays English: Probatio ships no translations, the key
plus placeholders is the contract a consumer localizes against.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

# One entry per distinct sentence. Where several validators share a sentence
# (like "expected a mapping" from the dict engine and the key groups), they
# share the key, so a translation covers both.
CATALOG: dict[str, str] = {
    "allowed_at_most_one_of": "at most one of {keys} is allowed",
    "allowed_one_of": "exactly one of {keys} is allowed",
    "byte_length_out_of_bounds": "byte length out of bounds",
    "cannot_be_changed": "{field!r} cannot be changed",
    "cannot_convert_to_set": "cannot be converted to a set: {detail}",
    "contains_duplicate_items": "contains duplicate items: {items}",
    "contains_unhashable_elements": "contains unhashable elements: {detail}",
    # A fragment, not a sentence: appended to a suggestion-carrying error's
    # message. ``candidates`` arrives pre-joined ("'a', 'b' or 'c'"); the raw
    # list is on the error's ``context["candidates"]`` for consumers that need
    # to join it themselves.
    "did_you_mean": ", did you mean {candidates}?",
    "does_not_match_pattern": "does not match the expected pattern",
    "element_not_valid": "item {position} ({item}) does not match any validator",
    "exclusive_group": "two or more values in the same group of exclusion {group!r}",
    "expected_alpha": "expected only ASCII letters",
    "expected_alphanumeric": "expected only ASCII letters and digits",
    "expected_ascii": "expected only ASCII characters",
    "expected_base64_string": "expected a Base64 string",
    "expected_boolean": "expected a boolean",
    "expected_cidr": "expected a CIDR network",
    "expected_collection": "expected a collection: {detail}",
    "expected_credit_card_number": "expected a credit card number",
    "expected_data_uri": "expected a data URI",
    "expected_discriminator": "expected {key} to be one of {values}",
    "expected_duration": "expected a duration",
    "expected_duration_detailed": "expected a duration like H:MM, H:MM:SS, an ISO 8601 duration like PT1H30M, or a number of seconds",
    "expected_email_address": "expected an email address",
    "expected_fqdn": "expected a fully-qualified domain name",
    "expected_hex_color": "expected a hex color like #rrggbb",
    "expected_hex_string": "expected a hex string",
    "expected_hexadecimal_integer": "expected a hexadecimal integer",
    "expected_hostname": "expected a hostname",
    "expected_iana_time_zone": "expected an IANA time zone",
    "expected_iban": "expected an IBAN",
    "expected_ip": "expected an IP address",
    "expected_ipv4": "expected an IPv4 address",
    "expected_ipv6": "expected an IPv6 address",
    "expected_iso_date": "expected an ISO 8601 date",
    "expected_iso_datetime": "expected an ISO 8601 datetime",
    "expected_iso_time": "expected an ISO 8601 time",
    "expected_json_string": "expected a JSON string",
    "expected_mac_address": "expected a MAC address",
    "expected_mapping": "expected a mapping",
    "expected_no_whitespace": "expected no whitespace",
    "expected_object": "expected a {cls!r}",
    "expected_percentage": "expected a percentage between 0 and 100",
    "expected_phone_number": "expected a phone number",
    "expected_port": "expected a port number between 1 and 65535",
    "expected_printable_ascii": "expected only printable ASCII characters",
    "expected_sequence": "expected a {expected}",
    "expected_sequence_of_items": "expected a sequence of {count} items",
    "expected_slug": "expected a slug",
    "expected_string": "expected a string",
    "expected_timezone_aware_datetime": "expected a timezone-aware datetime",
    "expected_type": "expected {expected}",
    "expected_type_or_one_of": "expected {expected} or one of {values}",
    "expected_ulid": "expected a ULID",
    "expected_unix_timestamp": "expected a Unix timestamp",
    "expected_url": "expected a URL",
    "expected_url_with_fqdn": "expected a URL with a fully-qualified domain name",
    "expected_utc_offset": "expected a UTC offset like +01:00, Z, or UTC",
    "expected_uuid": "expected a UUID",
    "expected_uuid_version": "expected a version {version} UUID",
    "expected_valid_regex": "expected a valid regular expression",
    "inclusive_group": "some but not all values in the same group of inclusion {group!r}",
    "invalid_credit_card_number": "invalid credit card number",
    "invalid_data_uri": "invalid data URI",
    "invalid_iban": "invalid IBAN",
    "invalid_json": "invalid JSON",
    "invalid_phone_number": "invalid phone number",
    "invalid_value": "invalid value",
    "invalid_value_or_type": "invalid value or type",
    "key_not_allowed": "key not allowed",
    "length_max": "length of value must be at most {max}",
    "length_min": "length of value must be at least {min}",
    "max_contains": "expected at most {max} matching item(s)",
    "min_contains": "expected at least {min} matching item(s)",
    "must_not_match_not_schema": "value must not match the 'not' schema",
    "no_valid_value": "no valid value found",
    "not_a_block_device": "not a block device",
    "not_a_collection": "value is not a collection",
    "not_a_directory": "not a directory",
    "not_a_fifo": "not a FIFO",
    "not_a_file": "not a file",
    "not_a_path": "not a path",
    "not_a_socket": "not a socket",
    "not_a_symlink": "not a symlink",
    "not_a_valid_option": "not a valid option",
    "not_a_valid_value": "not a valid value",
    "not_a_valid_value_detail": "not a valid value: {detail}",
    "not_enough_valid": "value matched {passed} alternatives, expected at least {min}",
    "path_does_not_exist": "path does not exist",
    "precision_must_equal": "precision must be equal to {precision}",
    "range_max": "value must be at most {max}",
    "range_max_exclusive": "value must be lower than {max}",
    "range_min": "value must be at least {min}",
    "range_min_exclusive": "value must be higher than {min}",
    "recursion_too_deep": "data is nested too deeply for this recursive schema",
    "required": "required key not provided",
    "required_any_of": "at least one of {keys} is required",
    "required_none_or_all_of": "either none or all of {keys} are required",
    "required_one_of": "exactly one of {keys} is required",
    "required_when_absent": "{key!r} is required when {triggers} is absent",
    "required_when_present": "{key!r} is required when {triggers} is present",
    "required_when_value": "{key!r} is required when {conditions}",
    "scale_must_equal": "scale must be equal to {scale}",
    "too_many_valid": "value matched {passed} alternatives, expected at most {max}",
    "value_does_not_match_format": "value does not match expected format {format}",
    "value_has_no_precision": "value has no precision",
    "value_multiple_of": "value must be a multiple of {factor}",
    "value_must_be_number_string": "value must be a number enclosed in a string",
    "value_must_contain": "value must contain {item!r}",
    "value_must_end_with": "value must end with {suffix!r}",
    "value_must_start_with": "value must start with {prefix!r}",
    "value_no_length": "value has no length",
    "value_not_allowed": "value is not allowed",
    "value_not_empty": "value must not be empty",
    "value_not_equal": "value is not equal to {target!r}",
    "value_not_one_of": "value must not be one of {values}",
    "value_not_sorted": "value is not sorted",
    "value_one_of": "value must be one of {values}",
    "value_was_not_false": "value was not false",
    "value_was_not_true": "value was not true",
    "write_once_already_set": "{field!r} is write-once and already set",
}


# How many members of a list placeholder an error message spells out. The
# structured ``placeholders`` on the error keep the complete list; only the
# rendered text is capped, so an attacker-sized container (a 100k-entry ``enum``
# from an untrusted schema, say) cannot turn every miss into megabytes of error
# text in logs.
_MAX_LISTED_VALUES = 40


# How much of one value quoted from the input a message shows, the same cap a
# rendered path segment has. Far longer than any real value, so normal output is
# untouched, but a multi-megabyte string cannot become a multi-megabyte message.
_MAX_QUOTED_LENGTH = 500


# How deep ``safe_repr`` rebuilds nested containers before it gives up on one.
# Each level costs a Python call frame (and a ``repr`` of what is below it), so
# an input nested thousands deep would otherwise hit the recursion limit.
_MAX_REBUILT_DEPTH = 50


def safe_repr(value: Any, _inside: frozenset[int] = frozenset()) -> str:  # noqa: PLR0911 - one return per value shape
    """Return ``repr(value)``, writing an integer too long for it in hex.

    Python refuses to turn an integer of more than 4300 decimal digits into
    text by default (``sys.set_int_max_str_digits``, a guard against quadratic
    conversion), so ``repr`` raises on one, and on any container holding one.
    Such an integer can arrive as input, and rendering an error about it must
    not raise, so it is written in hex, which has no limit. A container is
    rebuilt around its items only when its own ``repr`` refused; ``_inside``
    holds the containers being rebuilt, so one holding itself reads ``...``.
    The same rebuild covers a container holding an object whose own
    ``__repr__`` raises. Anything else that refuses renders as its type's name,
    and so does a value nested too deep for ``repr`` or past
    ``_MAX_REBUILT_DEPTH``.
    """
    try:
        return repr(value)
    except RecursionError:
        # Nested too deep for ``repr`` itself; rebuilding would go deeper still.
        return f"<{type(value).__name__}>"
    except Exception:  # noqa: BLE001, S110 - a caller's __repr__ may raise anything
        pass

    if isinstance(value, int):
        return int.__format__(int.__int__(value), "#x")
    if id(value) in _inside:
        return "..."
    if len(_inside) >= _MAX_REBUILT_DEPTH:
        return f"<{type(value).__name__}>"

    # The items are read through the base type's own methods, so a subclass
    # that overrides ``__iter__`` or ``items`` to raise cannot escape.
    inside = _inside | {id(value)}
    if isinstance(value, list):
        items = [safe_repr(item, inside) for item in list.__iter__(value)]
        return "[" + ", ".join(items) + "]"
    if isinstance(value, tuple):
        items = [safe_repr(item, inside) for item in tuple.__iter__(value)]
        return "(" + ", ".join(items) + ("," if len(items) == 1 else "") + ")"
    if isinstance(value, dict):
        pairs = (
            f"{safe_repr(key, inside)}: {safe_repr(item, inside)}"
            for key, item in dict.items(value)
        )
        return "{" + ", ".join(pairs) + "}"
    return f"<{type(value).__name__}>"


def capped_repr(value: Any) -> str:
    """Return ``safe_repr(value)``, escaped and cut to ``_MAX_QUOTED_LENGTH``.

    ``repr`` escapes what a string holds, but an object's own ``__repr__`` may
    hand back anything, so the text is escaped here as well.
    """
    return _quoted(safe_repr(value))


def _quoted(text: str) -> str:
    """Escape and cap text taken from the input, for quoting in a message.

    Capped before escaping too, so a huge input is not walked character by
    character; escaping only ever lengthens the text. A ``__str__`` or
    ``__repr__`` may hand back a ``str`` subclass, so the text is taken as a
    plain ``str`` first and none of that subclass's own methods run here.
    """
    return _capped(_escaped(_capped(str.__str__(text))))


def _escaped(text: str) -> str:
    """Write the characters that are not printable the way ``repr`` writes them.

    A newline, an ``ESC``, or a bidi override in the input can then not reshape
    the message or the log line it lands in.
    """
    if text.isprintable():
        return text

    return "".join(
        character if character.isprintable() else repr(character)[1:-1]
        for character in text
    )


def _capped(text: str) -> str:
    """Truncate text quoted from the input to ``_MAX_QUOTED_LENGTH`` characters."""
    if len(text) > _MAX_QUOTED_LENGTH:
        return text[: _MAX_QUOTED_LENGTH - 3] + "..."
    return text


def safe_str(value: Any) -> str:
    """Return ``str(value)``, falling back like ``safe_repr`` when it refuses."""
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - a caller's __str__ may raise anything
        return safe_repr(value)


class _Rendered:
    """A placeholder that renders through ``safe_str`` and ``safe_repr``.

    Used only when a template refused to format, so the common render pays
    nothing for it. Covers both ``{name}`` and ``{name!r}``, the two forms the
    catalog uses.
    """

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        """Wrap the placeholder value."""
        self.value = value

    def __format__(self, spec: str) -> str:
        """Format the value's safe text with the template's spec."""
        return format(safe_str(self.value), spec)

    def __repr__(self) -> str:
        """Render the value's safe repr."""
        return safe_repr(self.value)


def _is_list(value: Any) -> bool:
    """Whether the value really is a list, not an object that only claims to be.

    ``isinstance`` also believes a ``__class__`` that says ``list``, as a mock
    built to a list's spec has, and the base ``list`` methods refuse those.
    """
    return issubclass(type(value), list)


def _display(value: Any) -> Any:
    """Cap a long list placeholder for rendering; short values pass unchanged.

    The list is measured and sliced through ``list`` itself: a subclass keeps
    the limit, none of its own methods run, and only the members shown are
    ever copied.
    """
    if _is_list(value) and list.__len__(value) > _MAX_LISTED_VALUES:
        listed = list.__getitem__(value, slice(_MAX_LISTED_VALUES))
        shown = ", ".join(capped_repr(item) for item in listed)
        omitted = list.__len__(value) - _MAX_LISTED_VALUES
        return f"[{shown}, ...] ({omitted} more not shown)"

    return value


def _quote_item(value: Any) -> str:
    """Render one value quoted from the input, escaped and capped as a whole.

    It renders like ``str(value)``, which keeps an ordinary string bare
    (``item 0 (abc)``). The cap covers the whole text, so an item that is itself
    a long list still takes one value's worth of the message, and only the
    members ``_display`` lists of it are rendered at all.
    """
    if _is_list(value) and list.__len__(value) > _MAX_LISTED_VALUES:
        return _quoted(str(_display(value)))

    return _quoted(safe_str(value))


def _quote_items(values: Any) -> str:
    """Render a list of values quoted from the input, each escaped and capped.

    The list is one a validator built, so it is read as it is. Anything else,
    a subclass with its own ``__iter__`` included, is quoted as one value.
    """
    if type(values) is not list:
        return _quote_item(values)
    if len(values) > _MAX_LISTED_VALUES:
        return str(_display(values))
    return "[" + ", ".join(capped_repr(item) for item in values) + "]"


# The placeholder in each message that quotes a piece of the input itself, which
# is untrusted, and the function that renders it. The structured ``placeholders``
# on the error keep the raw value.
_INPUT_PLACEHOLDERS: dict[str, tuple[str, Callable[[Any], str]]] = {
    "contains_duplicate_items": ("items", _quote_items),
    "element_not_valid": ("item", _quote_item),
}


def plain_strings(values: Iterable[Any]) -> list[Any]:
    """Return the values for a placeholder, with ``str`` subclasses as ``str``.

    A ``StrEnum`` member then reads as its value in a message, not its repr.
    ``str.__str__`` takes the underlying string, never the subclass's own
    ``__str__``: a ``(str, Enum)`` member's ``str()`` is its name
    (``"Field.A"``), which would tell the reader to type the wrong thing.
    """
    # A plain ``str`` is by far the common member and needs no copy; asking its
    # exact type first keeps it off the slower ``str.__str__`` call.
    return [
        value
        if type(value) is str or not isinstance(value, str)
        else str.__str__(value)
        for value in values
    ]


def plain_string(value: Any) -> Any:
    """Return one placeholder value, with a ``str`` subclass as ``str``.

    The single-value form of ``plain_strings``, for a placeholder a template
    formats with ``!r``: a ``StrEnum`` group name then reads ``'to'``, like a
    plain string, not ``<Field.TO: 'to'>``.
    """
    if type(value) is str or not isinstance(value, str):
        return value
    return str.__str__(value)


def render(key: str, placeholders: dict[str, Any] | None) -> str:
    """Render the catalog template for ``key`` with the given placeholders."""
    template = CATALOG[key]
    if not placeholders:
        return template

    quoted, quote = _INPUT_PLACEHOLDERS.get(key, (None, _display))
    shown = {
        name: quote(value) if name == quoted else _display(value)
        for name, value in placeholders.items()
    }
    try:
        return template.format(**shown)
    except Exception:  # noqa: BLE001 - a caller's __str__ or __repr__ may raise anything
        # A placeholder holds an integer too long to print (see ``safe_repr``),
        # or an object whose own ``__str__`` or ``__repr__`` refuses.
        return template.format(
            **{name: _Rendered(value) for name, value in shown.items()},
        )
