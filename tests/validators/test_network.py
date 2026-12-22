"""Tests for the network validators (IP, network, hostname, port)."""

from __future__ import annotations

import collections
import ipaddress

import pytest

from probatio import (
    Coerce,
    Fqdn,
    Hostname,
    IPAddress,
    IPNetwork,
    IPv4Address,
    IPv6Address,
    MultipleInvalid,
    Port,
    Schema,
)
from probatio.error import HostnameInvalid, IpInvalid, RangeInvalid


def test_ipv4_address_validates_and_returns_unchanged() -> None:
    """IPv4Address validates the value and returns it unchanged (Coerce for object)."""
    assert Schema(IPv4Address())("192.0.2.1") == "192.0.2.1"


def test_ipv4_address_object_via_coerce() -> None:
    """The parsed ipaddress object is opt-in through Coerce, not the validator."""
    result = Schema(Coerce(ipaddress.IPv4Address))("192.0.2.1")
    assert result == ipaddress.IPv4Address("192.0.2.1")
    assert isinstance(result, ipaddress.IPv4Address)


def test_ipv4_address_rejects_a_bad_value() -> None:
    """A non-IPv4 value raises IpInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(IPv4Address())("not-an-ip")
    assert isinstance(caught.value.errors[0], IpInvalid)


def test_ipv6_address_validates_and_returns_unchanged() -> None:
    """IPv6Address validates the value and returns it unchanged."""
    assert Schema(IPv6Address())("::1") == "::1"


def test_ipv6_address_rejects_a_bad_value() -> None:
    """A non-IPv6 value raises IpInvalid."""
    with pytest.raises(MultipleInvalid):
        Schema(IPv6Address())("192.0.2.1")


def test_ip_address_accepts_either_version() -> None:
    """IPAddress accepts both v4 and v6, returning the value unchanged."""
    assert Schema(IPAddress())("192.0.2.1") == "192.0.2.1"
    assert Schema(IPAddress())("::1") == "::1"


def test_ip_address_rejects_a_bad_value() -> None:
    """A non-IP value raises IpInvalid."""
    with pytest.raises(MultipleInvalid):
        Schema(IPAddress())("nope")


def test_ip_network_validates_cidr() -> None:
    """IPNetwork validates a CIDR network and returns it unchanged."""
    assert Schema(IPNetwork())("192.0.2.0/24") == "192.0.2.0/24"


def test_ip_network_allows_host_bits() -> None:
    """Host bits are allowed and the value is returned unchanged, not normalized."""
    assert Schema(IPNetwork())("192.0.2.5/24") == "192.0.2.5/24"


def test_ip_network_rejects_a_bad_value() -> None:
    """A non-network value raises IpInvalid."""
    with pytest.raises(MultipleInvalid):
        Schema(IPNetwork())("nope")


@pytest.mark.parametrize(
    "validator",
    [IPNetwork, IPAddress, IPv4Address, IPv6Address],
)
def test_ip_validators_do_not_leak_on_hostile_input(validator: type) -> None:
    """A crafted value makes ``ipaddress`` raise odd errors; only Invalid may escape.

    ``ip_network('a/\\x00')`` reaches an ``AttributeError`` ('NoneType' has no
    attribute 'isascii') deep in CPython's prefix parser. A safe validator must turn
    that into ``Invalid``, not leak it. Found by the atheris fuzz harness.
    """
    for hostile in ("1.2.3.4/\x00", "::/\x00", "a\x00b", "/", "1/2/3"):
        with pytest.raises(MultipleInvalid):
            Schema(validator())(hostile)


def test_hostname_accepts_a_single_label() -> None:
    """A bare label like localhost is a valid hostname."""
    assert Schema(Hostname())("localhost") == "localhost"


def test_hostname_accepts_a_dotted_name_and_trailing_dot() -> None:
    """A dotted name validates, and a single trailing root dot is allowed."""
    assert Schema(Hostname())("host.example.com") == "host.example.com"
    assert Schema(Hostname())("host.example.com.") == "host.example.com."


@pytest.mark.parametrize(
    "value",
    [
        123,  # not a string
        "",  # empty
        "-bad",  # leading hyphen
        "bad-",  # trailing hyphen
        "a..b",  # empty label
        "ho st",  # invalid character
        "a" * 64,  # label too long
        "a." + "b" * 300,  # whole name too long
    ],
)
def test_hostname_rejects_invalid(value: object) -> None:
    """A malformed hostname raises HostnameInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Hostname())(value)
    assert isinstance(caught.value.errors[0], HostnameInvalid)


def test_fqdn_requires_a_dotted_name() -> None:
    """Fqdn accepts a dotted name but rejects a bare label."""
    assert Schema(Fqdn())("host.example.com") == "host.example.com"
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Fqdn())("localhost")
    assert isinstance(caught.value.errors[0], HostnameInvalid)


def test_fqdn_rejects_a_non_string() -> None:
    """A non-string value is not a valid FQDN."""
    with pytest.raises(MultipleInvalid):
        Schema(Fqdn())(123)


def test_port_accepts_int_and_string() -> None:
    """Port accepts an int or an int-like string, returning an int."""
    assert Schema(Port())(8080) == 8080
    assert Schema(Port())("443") == 443


@pytest.mark.parametrize("value", [0, 70000, "nope", 8080.7])
def test_port_rejects_out_of_range_or_non_numeric(value: object) -> None:
    """A port out of 1..65535, a non-numeric, or a fractional float raises RangeInvalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Port())(value)
    assert isinstance(caught.value.errors[0], RangeInvalid)


def test_port_accepts_an_integral_float() -> None:
    """A float with no fractional part is a valid port and returns as an int."""
    assert Schema(Port())(8080.0) == 8080


@pytest.mark.parametrize("value", [True, False])
def test_port_rejects_a_bool(value: object) -> None:
    """A bool is an int but never a port, so it raises rather than passing as 1 or 0."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(Port())(value)
    assert isinstance(caught.value.errors[0], RangeInvalid)


@pytest.mark.parametrize(
    "validator",
    [IPv4Address(), IPv6Address(), IPAddress(), IPNetwork()],
)
def test_ip_validators_reject_a_bool(validator: object) -> None:
    """A bool is not an IP address, even though ipaddress would coerce an int."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(validator)(True)
    assert isinstance(caught.value.errors[0], IpInvalid)


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        (IPAddress(), "fe80::1%a b\r\nHost: x"),
        (IPAddress(), "fe80::1%"),
        (IPv6Address(), "fe80::1%eth 0"),
        (IPNetwork(), "fe80::1%x y/64"),
    ],
)
def test_ip_validators_reject_a_bad_zone_id(validator: object, value: str) -> None:
    """An IPv6 zone id with whitespace, control characters, or nothing is invalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(validator)(value)
    assert isinstance(caught.value.errors[0], IpInvalid)


_BAD_ZONE = "fe80::1%a b\r\nHost: x"


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        (IPAddress(), ipaddress.IPv6Address(_BAD_ZONE)),
        (IPv6Address(), ipaddress.IPv6Address(_BAD_ZONE)),
        (IPNetwork(), (_BAD_ZONE, 128)),
        (IPNetwork(), (ipaddress.IPv6Address(_BAD_ZONE), 128)),
        (IPNetwork(), ipaddress.IPv6Network(f"{_BAD_ZONE}/128")),
    ],
)
def test_ip_validators_reject_a_bad_zone_id_in_a_non_string_form(
    validator: object, value: object
) -> None:
    """A bad zone id on an address object, a network object, or a pair is invalid."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(validator)(value)
    assert isinstance(caught.value.errors[0], IpInvalid)


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        (IPAddress(), ipaddress.IPv6Address("fe80::1%eth0")),
        (IPAddress(), ipaddress.IPv6Address("fe80::1")),
        (IPAddress(), ipaddress.IPv4Address("192.0.2.1")),
        (IPNetwork(), ("fe80::1%eth0", 128)),
        (IPNetwork(), ipaddress.IPv6Network("fe80::/64")),
        (IPNetwork(), ("192.0.2.0", 24)),
    ],
)
def test_ip_validators_accept_a_non_string_form(
    validator: object, value: object
) -> None:
    """An address object, a network object, or a pair with a sane zone stays valid."""
    assert Schema(validator)(value) is value


@pytest.mark.parametrize(
    ("validator", "text"),
    [
        (IPv6Address(), _BAD_ZONE),
        (IPAddress(), _BAD_ZONE),
        (IPNetwork(), f"{_BAD_ZONE}/128"),
    ],
)
def test_ip_validators_reject_a_bad_zone_id_in_a_string_like_object(
    validator: object, text: str
) -> None:
    """An object ipaddress parses by its text has the zone in that text checked."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(validator)(collections.UserString(text))
    assert isinstance(caught.value.errors[0], IpInvalid)


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        (IPv6Address(), collections.UserString("fe80::1%eth0")),
        (IPAddress(), collections.UserString("192.0.2.1")),
        (IPAddress(), int(ipaddress.IPv4Address("192.0.2.1"))),
        (IPAddress(), ipaddress.IPv4Address("192.0.2.1").packed),
        (IPNetwork(), collections.UserString("fe80::/64")),
    ],
)
def test_ip_validators_accept_the_other_forms_ipaddress_takes(
    validator: object, value: object
) -> None:
    """A string-like object, an integer, and packed bytes stay valid."""
    assert Schema(validator)(value) is value


_BAD_ZONE = "fe80::1%a b\r\nHost: x"


class _LyingString(str):
    """A string holding a clean zone whose text claims a hostile one."""

    __slots__ = ()

    def __str__(self) -> str:
        return _BAD_ZONE


class _LyingAddress(ipaddress.IPv6Address):
    """An address holding a clean zone whose text claims a hostile one."""

    __slots__ = ()

    def __str__(self) -> str:
        return _BAD_ZONE


@pytest.mark.parametrize("validator", [IPv6Address(), IPAddress(), IPNetwork()])
@pytest.mark.parametrize(
    "value", [_LyingString("fe80::1%eth0"), _LyingAddress("fe80::1%eth0")]
)
def test_ip_validators_check_the_text_ipaddress_parses_of_a_subclass(
    validator: object, value: object
) -> None:
    """A subclass is judged by the text ipaddress reads, not by what it holds."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(validator)(value)
    assert isinstance(caught.value.errors[0], IpInvalid)


@pytest.mark.parametrize("validator", [IPv6Address, IPAddress])
def test_ip_validators_ignore_an_address_subclass_overriding_scope_id(
    validator: type,
) -> None:
    """A zoned address object passes without its own scope_id being run."""

    class _RefusesScopeId(ipaddress.IPv6Address):
        __slots__ = ()

        @property
        def scope_id(self) -> str:
            message = "no zone"
            raise RuntimeError(message)

    value = _RefusesScopeId("fe80::1%eth0")
    assert Schema(validator())(value) is value


@pytest.mark.parametrize("validator", [IPv6Address, IPAddress, IPNetwork])
def test_ip_validators_ignore_a_str_subclass_overriding_partition(
    validator: type,
) -> None:
    """A zoned address in a str subclass passes without its partition being run."""

    class _RefusesPartition(str):
        __slots__ = ()

        def partition(self, _separator: str) -> tuple[str, str, str]:
            message = "no splitting"
            raise RuntimeError(message)

    value = _RefusesPartition("fe80::1%eth0")
    assert Schema(validator())(value) is value


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        (IPAddress(), "fe80::1%eth0"),
        (IPAddress(), "fe80::1%1"),
        (IPv6Address(), "fe80::1%en0.100"),
        (IPNetwork(), "fe80::1%eth0/64"),
    ],
)
def test_ip_validators_accept_a_zone_id(validator: object, value: str) -> None:
    """An interface name or index as zone id stays valid and comes back unchanged."""
    assert Schema(validator)(value) == value


def test_custom_messages() -> None:
    """A custom message replaces the default on failure."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(IPv4Address(msg="bad ip"))("x")
    assert caught.value.errors[0].error_message == "bad ip"


def test_ip_network_leaves_the_members_of_a_malformed_tuple_alone() -> None:
    """A tuple no network reads is refused by its shape, its members never read."""

    class _RefusesText:
        def __repr__(self) -> str:
            message = "no text"
            raise RuntimeError(message)

    for malformed in ((), (_RefusesText(), 128, 0)):
        with pytest.raises(MultipleInvalid) as caught:
            Schema(IPNetwork())(malformed)
        assert isinstance(caught.value.errors[0], IpInvalid)


def test_ip_validators_accept_a_string_subclass_with_an_unhashable_class() -> None:
    """A string subclass whose metaclass refuses hashing still validates."""

    class _Unhashable(type):
        __hash__ = None  # type: ignore[assignment]

    class _Text(str, metaclass=_Unhashable):
        __slots__ = ()

    value = _Text("fe80::1%eth0")

    assert Schema(IPv6Address())(value) is value


@pytest.mark.parametrize("validator", [IPv6Address(), IPAddress()])
def test_ip_address_validators_never_open_a_tuple(validator: object) -> None:
    """An address validator reads a tuple by its text, its members' text unasked."""

    class _RefusesText:
        def __str__(self) -> str:
            message = "no text"
            raise RuntimeError(message)

        __repr__ = object.__repr__

    with pytest.raises(MultipleInvalid) as caught:
        Schema(validator)((_RefusesText(), 128))
    assert isinstance(caught.value.errors[0], IpInvalid)
