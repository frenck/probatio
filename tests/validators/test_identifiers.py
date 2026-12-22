"""Tests for the identifier validators (UUID, MAC address)."""

from __future__ import annotations

import uuid as uuid_module

import pytest

from probatio import (
    ULID,
    UUID,
    MacAddress,
    MultipleInvalid,
    NormalizeMacAddress,
    Schema,
)
from probatio.error import MacAddressInvalid, UuidInvalid, ValueInvalid

_SAMPLE = "12345678-1234-5678-1234-567812345678"


def test_uuid_validates_a_string() -> None:
    """UUID validates a UUID string and returns it unchanged (Coerce for the object)."""
    assert Schema(UUID())(_SAMPLE) == _SAMPLE


def test_uuid_accepts_an_existing_uuid() -> None:
    """An existing uuid.UUID passes through unchanged."""
    value = uuid_module.uuid4()
    assert Schema(UUID())(value) is value


def test_uuid_object_via_coerce() -> None:
    """The parsed uuid.UUID object is opt-in through Coerce, not the validator."""
    from probatio import Coerce  # noqa: PLC0415

    result = Schema(Coerce(uuid_module.UUID))(_SAMPLE)
    assert result == uuid_module.UUID(_SAMPLE)
    assert isinstance(result, uuid_module.UUID)


def test_uuid_rejects_a_bad_value() -> None:
    """A non-UUID value raises UuidInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID())("not-a-uuid")
    assert isinstance(caught.value.errors[0], UuidInvalid)


@pytest.mark.parametrize(
    "value",
    [
        _SAMPLE.upper(),
        _SAMPLE.replace("-", ""),
        "{" + _SAMPLE + "}",
        "{" + _SAMPLE.replace("-", "") + "}",
        "urn:uuid:" + _SAMPLE,
    ],
)
def test_uuid_accepts_the_documented_forms(value: str) -> None:
    """Hyphenated or bare hex of either case, in braces or with urn:uuid:, is valid."""
    assert Schema(UUID())(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "1234567812345678123456781234567\n",
        "0x345678123456781234567812345678",
        "123456781234567_1234567812345678",
        "+2345678123456781234567812345678",
        "\u0661" * 32,
        "{{{{" + _SAMPLE + "}}",
        "1234-5678" + _SAMPLE.replace("-", "")[8:] + "--",
        "urn:uuid:urn:uuid:" + _SAMPLE,
        "uuid:" + _SAMPLE,
        "{urn:uuid:" + _SAMPLE + "}",
        "1234567-81234-5678-1234-567812345678",
    ],
)
def test_uuid_rejects_what_only_int_parsing_allows(value: str) -> None:
    """A string uuid.UUID parses only through int() leniency raises UuidInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID())(value)
    assert isinstance(caught.value.errors[0], UuidInvalid)


def test_uuid_rejects_a_value_whose_str_raises() -> None:
    """A value whose __str__ raises TypeError is invalid, not a leaked TypeError."""

    class Unprintable:
        def __str__(self) -> str:
            raise TypeError

    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID())(Unprintable())
    assert isinstance(caught.value.errors[0], UuidInvalid)


def test_uuid_rejects_a_str_subclass_whose_methods_raise() -> None:
    """A str subclass that stays itself and raises mid-parse is invalid, not a leak."""

    class _RefusesReplace(str):
        __slots__ = ()

        def __str__(self) -> str:
            return self

        def replace(self, *_args: object) -> str:
            message = "no replacing"
            raise ValueError(message)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID())(_RefusesReplace("12345678-1234-5678-1234-567812345678"))
    assert isinstance(caught.value.errors[0], UuidInvalid)


def test_uuid_rejects_a_value_whose_class_raises() -> None:
    """A value whose __class__ lookup raises is invalid, not a leaked ValueError."""

    class _RefusesClass:
        @property
        def __class__(self) -> type:  # type: ignore[override]
            message = "no class"
            raise ValueError(message)

    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID())(_RefusesClass())
    assert isinstance(caught.value.errors[0], UuidInvalid)


def test_ulid_ignores_a_str_subclass_overriding_its_checks() -> None:
    """A valid ULID in a str subclass passes without its own methods being run."""

    class _RefusesChecks(str):
        __slots__ = ()

        def isascii(self) -> bool:
            message = "no checking"
            raise TypeError(message)

        def upper(self) -> str:
            message = "no folding"
            raise TypeError(message)

    value = _RefusesChecks("01ARZ3NDEKTSV4RRFFQ69G5FAV")
    assert Schema(ULID())(value) is value


def test_uuid_version_pin() -> None:
    """A version-pinned UUID accepts the right version and rejects others."""
    v4 = str(uuid_module.uuid4())
    assert Schema(UUID(version=4))(v4) == v4

    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID(version=4))(_SAMPLE)  # this sample is version 1-shaped
    assert isinstance(caught.value.errors[0], UuidInvalid)


@pytest.mark.parametrize(
    "value",
    ["AA:BB:CC:DD:EE:FF", "aa-bb-cc-dd-ee-ff", "aabb.ccdd.eeff", "AABBCCDDEEFF"],
)
def test_mac_address_validates_and_returns_unchanged(value: str) -> None:
    """MacAddress accepts common forms and returns the value unchanged."""
    assert Schema(MacAddress())(value) == value


@pytest.mark.parametrize(
    "value",
    [
        123,
        "xx",
        "AA:BB:CC",
        "AA:BB:CC:DD:EE:GG",
        # A single, consistent separator is required, so these are rejected:
        "aa:bb-cc.dd:ee:ff",  # mixed separators
        "aa.bb.cc.dd.ee.ff",  # dots, but not the three-group Cisco form
        "aabbc.cddee.ff",  # dot form, wrong grouping
        "AA:BB:CC:DD:EE:FF:",  # trailing separator
        "aa::bb:cc:dd:ee:ff",  # empty octet
    ],
)
def test_mac_address_rejects_invalid(value: object) -> None:
    """A non-string, malformed, or mixed-separator MAC raises MacAddressInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(MacAddress())(value)
    assert isinstance(caught.value.errors[0], MacAddressInvalid)


@pytest.mark.parametrize(
    "value",
    ["AA:BB:CC:DD:EE:FF", "aa-bb-cc-dd-ee-ff", "aabb.ccdd.eeff", "AABBCCDDEEFF"],
)
def test_normalize_mac_address_canonicalizes(value: str) -> None:
    """NormalizeMacAddress returns the lowercase colon form."""
    assert Schema(NormalizeMacAddress())(value) == "aa:bb:cc:dd:ee:ff"


def test_normalize_mac_address_upper_and_separator() -> None:
    """upper and separator control the canonical output."""
    got = Schema(NormalizeMacAddress(upper=True))("aa-bb-cc-dd-ee-ff")
    assert got == "AA:BB:CC:DD:EE:FF"
    assert (
        Schema(NormalizeMacAddress(separator="-"))("aabbccddeeff")
        == "aa-bb-cc-dd-ee-ff"
    )
    assert (
        Schema(NormalizeMacAddress(separator=""))("AA:BB:CC:DD:EE:FF") == "aabbccddeeff"
    )
    assert (
        Schema(NormalizeMacAddress(upper=True, separator="-"))("aabbccddeeff")
        == "AA-BB-CC-DD-EE-FF"
    )


@pytest.mark.parametrize("value", ["nope", "aa:bb-cc.dd:ee:ff"])
def test_normalize_mac_address_rejects_invalid(value: str) -> None:
    """NormalizeMacAddress rejects a malformed or mixed-separator MAC."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(NormalizeMacAddress())(value)
    assert isinstance(caught.value.errors[0], MacAddressInvalid)


def test_custom_messages() -> None:
    """A custom message replaces the default on failure."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(UUID(msg="bad uuid"))("x")
    assert caught.value.errors[0].error_message == "bad uuid"


def test_ulid_validates_and_returns_unchanged() -> None:
    """ULID accepts a 26-char Crockford base32 string of either case, unchanged."""
    assert Schema(ULID())("01arz3ndektsv4rrffq69g5fav") == "01arz3ndektsv4rrffq69g5fav"
    assert Schema(ULID())("01ARZ3NDEKTSV4RRFFQ69G5FAV") == "01ARZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.mark.parametrize(
    "value",
    [
        "short",
        "01arz3ndektsv4rrffq69g5fai",
        5,
        # 26 code points, but ``.upper()`` expands ß to SS (27 chars): still not a ULID.
        "0123456789ABCDEFGHJKMNPQRß",
        # The long s upper-cases to an ASCII ``S``, which is in the alphabet.
        "\u017f" * 26,
    ],
)
def test_ulid_rejects_invalid(value: object) -> None:
    """A wrong length, a bad or non-ASCII character, or a non-string is invalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(ULID())(value)
    assert isinstance(caught.value.errors[0], ValueInvalid)


def test_ulid_rejects_an_object_that_only_claims_to_be_a_string() -> None:
    """An object spoofing ``str`` through ``__class__`` is invalid, not a TypeError."""

    class _ClaimsToBeString:
        __class__ = str  # type: ignore[assignment]

    with pytest.raises(MultipleInvalid) as caught:
        Schema(ULID())(_ClaimsToBeString())
    assert caught.value.errors[0].translation_key == "expected_ulid"
