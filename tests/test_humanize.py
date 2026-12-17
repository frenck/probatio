"""Tests for human-readable error rendering."""

from __future__ import annotations

import pytest

from probatio import Error, Exclusive, Inclusive, Required, Schema, Secret
from probatio.humanize import (
    MAX_VALIDATION_ERROR_ITEM_LENGTH,
    humanize_error,
    validate_with_humanized_errors,
)


def test_validate_with_humanized_errors_passes_valid_data() -> None:
    """A valid value is returned unchanged."""
    assert validate_with_humanized_errors({"port": 80}, Schema({"port": int})) == {
        "port": 80,
    }


def test_validate_with_humanized_errors_raises_error() -> None:
    """An invalid value raises Error carrying the humanized message."""
    with pytest.raises(Error) as caught:
        validate_with_humanized_errors({"port": "nope"}, Schema({"port": int}))
    assert "Got 'nope'" in str(caught.value)


def test_humanize_single_error_shows_path_and_value() -> None:
    """A single error renders with its message, path, and the offending value."""
    schema = Schema({"port": int})
    with pytest.raises(Exception) as caught:  # noqa: PT011
        schema({"port": "nope"})
    message = humanize_error({"port": "nope"}, caught.value)

    assert "expected int" in message
    assert "at 'port'" in message
    assert "Got 'nope'" in message


def test_humanize_multiple_errors_joined() -> None:
    """Multiple errors render one per line, sorted."""
    schema = Schema({"a": int, "b": int})
    with pytest.raises(Exception) as caught:  # noqa: PT011
        schema({"a": "x", "b": "y"})
    message = humanize_error({"a": "x", "b": "y"}, caught.value)

    assert len(message.splitlines()) == 2


def test_humanize_redacts_a_failed_secret_value() -> None:
    """A value under a Secret key is redacted, never echoed into the message."""
    schema = Schema({Required(Secret("password")): int, Required("user"): str})
    data = {"password": "hunter2-secret", "user": 123}
    with pytest.raises(Exception) as caught:  # noqa: PT011
        schema(data)
    message = humanize_error(data, caught.value)
    assert "hunter2-secret" not in message
    assert "<redacted>" in message
    # A non-secret field's value is still shown, redaction is targeted.
    assert "Got 123" in message


def test_humanize_truncates_long_values() -> None:
    """A very long offending value is truncated to the configured length."""
    schema = Schema({"v": int})
    big = "x" * (MAX_VALIDATION_ERROR_ITEM_LENGTH + 100)
    with pytest.raises(Exception) as caught:  # noqa: PT011
        schema({"v": big})
    message = humanize_error({"v": big}, caught.value)

    assert message.endswith("...")


def test_humanize_missing_key_renders_none() -> None:
    """A path that does not exist in the data renders the value as None."""
    schema = Schema({Required("name"): str})
    with pytest.raises(Exception) as caught:  # noqa: PT011
        schema({})
    message = humanize_error({}, caught.value)

    assert "required key not provided" in message
    assert "Got None" in message


def test_humanize_group_error_does_not_show_a_same_named_key() -> None:
    """A group error does not show the value of a key named like the group."""
    schema = Schema(
        {Exclusive("a", "g"): int, Exclusive("b", "g"): int, "g": int},
    )
    data = {"a": 1, "b": 2, "g": 5}
    with pytest.raises(Error) as caught:
        schema(data)

    assert humanize_error(data, caught.value).endswith("at '<g>'. Got None")


def test_humanize_group_error_does_not_show_a_secret_sibling() -> None:
    """A group error does not print the mapping, so a Secret sibling stays hidden."""
    schema = Schema(
        {
            "x": {
                Inclusive("a", "g"): int,
                Inclusive("b", "g"): int,
                Secret("password"): str,
            },
        },
    )
    data = {"x": {"a": 1, "password": "hunter2"}}
    with pytest.raises(Error) as caught:
        schema(data)

    message = humanize_error(data, caught.value)
    assert message.endswith("at 'x.<g>'. Got None")
    assert "hunter2" not in message


def test_max_length_constant_is_exposed() -> None:
    """The truncation constant is part of the public surface."""
    assert isinstance(MAX_VALIDATION_ERROR_ITEM_LENGTH, int)


def test_humanize_error_appends_locations_from_a_locator() -> None:
    """A locator enriches each error line with the source location it points at."""
    from probatio import Location, MultipleInvalid  # noqa: PLC0415

    schema = Schema({Required("port"): int})

    def locator(path: object) -> Location | None:
        return Location(line=2, column=7, file="config.yaml") if path else None

    try:
        schema({"port": "nope"})
    except MultipleInvalid as err:
        rendered = humanize_error({"port": "nope"}, err, locator=locator)

    assert "(at config.yaml:2:7)" in rendered


def test_humanize_error_without_a_locator_is_unchanged() -> None:
    """Omitting the locator leaves the message exactly as before (no location)."""
    from probatio import MultipleInvalid  # noqa: PLC0415

    schema = Schema({Required("port"): int})
    try:
        schema({"port": "nope"})
    except MultipleInvalid as err:
        rendered = humanize_error({"port": "nope"}, err)

    assert "(at " not in rendered


def test_humanize_error_locator_returning_none_adds_no_location() -> None:
    """When the locator cannot place an error, the line is left without a location."""
    from probatio import MultipleInvalid  # noqa: PLC0415

    schema = Schema({Required("port"): int})
    try:
        schema({"port": "nope"})
    except MultipleInvalid as err:
        rendered = humanize_error({"port": "nope"}, err, locator=lambda _path: None)

    assert "(at" not in rendered


class _ReprRefuses:
    """A value or key whose ``__repr__`` raises."""

    def __repr__(self) -> str:
        raise RuntimeError


class _StrRefuses(str):
    """A ``str`` subclass whose ``__str__`` and ``__repr__`` raise."""

    __slots__ = ()

    def __str__(self) -> str:
        raise RuntimeError

    def __repr__(self) -> str:
        raise RuntimeError


@pytest.mark.parametrize(
    "key",
    [_ReprRefuses(), _StrRefuses("xy"), _StrRefuses("x y")],
    ids=["repr", "str-bare", "str-bracketed"],
)
def test_humanize_renders_a_key_whose_repr_raises(key: object) -> None:
    """A key whose str or repr raises renders by type name, with or without a locator."""
    data = {key: "nope"}
    with pytest.raises(Error) as caught:
        Schema({object: int})(data)
    name = type(key).__name__
    expected = f"expected int at '[<{name}>]'. Got 'nope'"

    assert humanize_error(data, caught.value) == expected
    assert humanize_error(data, caught.value, locator=lambda _path: None) == expected


def test_humanize_renders_a_value_whose_repr_raises() -> None:
    """An offending value whose repr raises renders as its type name."""
    data = {"port": _ReprRefuses()}
    with pytest.raises(Error) as caught:
        Schema({"port": int})(data)

    assert humanize_error(data, caught.value) == (
        "expected int at 'port'. Got <_ReprRefuses>"
    )
