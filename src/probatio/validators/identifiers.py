"""Identifier validators: UUID, ULID, and MAC address.

Every validator here checks its value and returns it unchanged (``UUID`` accepts the
common textual UUID forms, ``ULID`` a Crockford base32 string, ``MacAddress`` the
common MAC forms). Use ``Coerce(uuid.UUID)`` for the parsed ``uuid.UUID`` object,
``NormalizeMacAddress`` for a canonical MAC string, and ``Upper``/``Lower`` to fold a
ULID's or any string's case.
"""

from __future__ import annotations

import re
import typing
import uuid as uuid_module

from probatio.error import MacAddressInvalid, UuidInvalid, ValueInvalid
from probatio.validators._base import _SafeValidator

_MAC_LENGTH = 12
# The accepted MAC forms, each with a single, consistent separator: six colon- or
# hyphen-separated octets, three dot-separated hextets (the Cisco form), or twelve
# bare hex digits. A mixed form like ``aa:bb-cc.dd:ee:ff`` matches none of these.
_MAC_RE = re.compile(
    r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}"
    r"|[0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5}"
    r"|[0-9A-Fa-f]{4}(?:\.[0-9A-Fa-f]{4}){2}"
    r"|[0-9A-Fa-f]{12}",
)
# Crockford base32, the ULID alphabet (excludes I, L, O, U).
_ULID_CHARS = frozenset("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
_ULID_LENGTH = 26
# The textual UUID forms accepted: 32 hex digits, bare or in the canonical 8-4-4-4-12
# hyphenated grouping, optionally wrapped in one pair of braces or prefixed with one
# ``urn:uuid:``. ``uuid.UUID`` alone is far looser, since it strips every brace,
# hyphen, and prefix it finds and then hands the rest to ``int(..., 16)``.
_UUID_HEX = r"(?:[0-9A-Fa-f]{32}|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})"
_UUID_RE = re.compile(rf"(?:urn:uuid:)?{_UUID_HEX}|\{{{_UUID_HEX}\}}")


class ULID(_SafeValidator):
    """Require a ULID string, returning it unchanged.

    A ULID is 26 Crockford base32 characters, case-insensitive. The value is
    validated and returned as given; use ``Upper`` to fold it to the canonical upper
    case. It is not parsed into a dedicated type (that needs a third-party library).
    """

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __call__[T](self, value: T) -> T:
        """Return the value if it is a valid ULID, else raise ValueInvalid."""
        if not isinstance(value, str):
            raise ValueInvalid(self.msg, code="ulid", translation_key="expected_ulid")

        # Require ASCII before folding case: ``str.upper`` maps some non-ASCII
        # letters onto the alphabet (the long s, U+017F, upper-cases to ``"S"``) or
        # changes the length (``"ß".upper() == "SS"``). Both calls go through
        # ``str`` itself, so a subclass's own overrides are never run. An object
        # that only claims to be a string (through ``__class__``) is refused by
        # them with a TypeError.
        try:
            candidate = str.upper(value) if str.isascii(value) else ""
        except TypeError as exc:
            raise ValueInvalid(
                self.msg, code="ulid", translation_key="expected_ulid"
            ) from exc

        if len(candidate) != _ULID_LENGTH or not _ULID_CHARS.issuperset(candidate):
            raise ValueInvalid(self.msg, code="ulid", translation_key="expected_ulid")

        return value


class UUID(_SafeValidator):
    """Validate a UUID, returning the value unchanged.

    Accepts 32 hex digits, hyphenated (8-4-4-4-12) or bare, optionally wrapped in
    braces or prefixed with ``urn:uuid:``, and an existing ``uuid.UUID``. With
    ``version`` set, the value must be that version. The value is returned as given;
    use ``Coerce(uuid.UUID)`` for the parsed ``uuid.UUID`` object instead.
    """

    def __init__(self, msg: str | None = None, version: int | None = None) -> None:
        """Store an optional custom message and an optional version to require."""
        self.msg = msg
        self.version = version

    def __call__[T](self, value: T) -> T:
        """Return the value if it is a valid UUID, else raise UuidInvalid."""
        # Every step that touches the value is guarded, not just ``str``: the
        # ``isinstance`` check reads a ``__class__`` the value may define, and a
        # ``str`` subclass can hand back itself from ``__str__``, after which
        # ``uuid.UUID`` calls methods it may have overridden.
        parsed: uuid_module.UUID | None
        try:
            if isinstance(value, uuid_module.UUID):
                parsed = value
            else:
                text = str(value)
                matches = _UUID_RE.fullmatch(text) is not None
                parsed = uuid_module.UUID(text) if matches else None
        except (ValueError, TypeError) as exc:
            raise UuidInvalid(self.msg, translation_key="expected_uuid") from exc

        if parsed is None:
            raise UuidInvalid(self.msg, translation_key="expected_uuid")

        if self.version is not None and parsed.version != self.version:
            raise UuidInvalid(
                self.msg,
                translation_key="expected_uuid_version",
                placeholders={"version": self.version},
            )

        return value


def _clean_mac(value: typing.Any, msg: str | None) -> str:
    """Validate a MAC address, returning the bare lowercase hex, else raise.

    Only a single, consistent separator is accepted: a mixed form (``aa:bb-cc``) or
    a wrong grouping (``aabbc.cddee.ff``) is rejected, not silently stripped.
    """
    if not isinstance(value, str) or _MAC_RE.fullmatch(value) is None:
        raise MacAddressInvalid(msg, translation_key="expected_mac_address")

    return value.replace(":", "").replace("-", "").replace(".", "").lower()


class MacAddress(_SafeValidator):
    """Validate a MAC address, returning the value unchanged.

    Accepts the six-octet colon or hyphen forms, the three-group dot form (Cisco),
    and bare twelve-digit hex, each with a single consistent separator. A mixed or
    misgrouped form is rejected. Use ``NormalizeMacAddress`` for the canonical form.
    """

    def __init__(self, msg: str | None = None) -> None:
        """Store an optional custom message."""
        self.msg = msg

    def __call__[T](self, value: T) -> T:
        """Return the value if it is a valid MAC address, else raise MacAddressInvalid."""
        _clean_mac(value, self.msg)
        return value


class NormalizeMacAddress(_SafeValidator):
    """Validate a MAC address and return it in canonical form.

    Accepts the same forms as ``MacAddress`` (a single consistent separator only),
    and returns the lowercase, colon-separated form by default. Pass ``upper=True``
    for uppercase, and ``separator=`` to change the separator (for example ``"-"``,
    or ``""`` for bare hex).
    """

    def __init__(
        self,
        *,
        upper: bool = False,
        separator: str = ":",
        msg: str | None = None,
    ) -> None:
        """Store the normalization options and an optional message."""
        self.upper = upper
        self.separator = separator
        self.msg = msg

    def __call__(self, value: typing.Any) -> str:
        """Return the MAC address in canonical form, else raise MacAddressInvalid."""
        cleaned = _clean_mac(value, self.msg)
        octets = cleaned.upper() if self.upper else cleaned
        return self.separator.join(
            octets[index : index + 2] for index in range(0, _MAC_LENGTH, 2)
        )
