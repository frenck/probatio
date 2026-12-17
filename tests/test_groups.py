"""Tests for the Exclusive and Inclusive dict-group markers."""

from __future__ import annotations

from enum import Enum, IntEnum, StrEnum
from typing import TYPE_CHECKING

import pytest

from probatio import (
    Any,
    Coerce,
    Exclusive,
    Inclusive,
    MultipleInvalid,
    Required,
    Schema,
    VirtualPathComponent,
)
from probatio.error import (
    ExclusiveInvalid,
    InclusiveInvalid,
    RequiredFieldInvalid,
    render_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def test_exclusive_allows_at_most_one() -> None:
    """Exclusive lets one key from the group through, or none."""
    schema = Schema(
        {
            Exclusive("a", "ab"): int,
            Exclusive("b", "ab"): int,
        },
    )
    assert schema({"a": 1}) == {"a": 1}
    assert schema({}) == {}


def test_exclusive_rejects_more_than_one() -> None:
    """Providing two keys from the same exclusive group fails."""
    schema = Schema(
        {
            Exclusive("a", "ab"): int,
            Exclusive("b", "ab"): int,
        },
    )
    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1, "b": 2})
    assert isinstance(caught.value.errors[0], ExclusiveInvalid)


def test_inclusive_requires_all_or_none() -> None:
    """Inclusive accepts all the group keys together, or none of them."""
    schema = Schema(
        {
            Inclusive("a", "ab"): int,
            Inclusive("b", "ab"): int,
        },
    )
    assert schema({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    assert schema({}) == {}


def test_inclusive_rejects_partial_group() -> None:
    """Providing only some keys of an inclusive group fails."""
    schema = Schema(
        {
            Inclusive("a", "ab"): int,
            Inclusive("b", "ab"): int,
        },
    )
    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1})
    assert isinstance(caught.value.errors[0], InclusiveInvalid)


def test_exclusive_uses_a_custom_message() -> None:
    """An Exclusive marker's msg replaces the default group error message."""
    schema = Schema(
        {
            Exclusive("a", "ab", msg="pick one"): int,
            Exclusive("b", "ab", msg="pick one"): int,
        },
    )
    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1, "b": 2})
    assert caught.value.errors[0].error_message == "pick one"


def test_inclusive_uses_a_custom_message() -> None:
    """An Inclusive marker's msg replaces the default group error message."""
    schema = Schema(
        {
            Inclusive("a", "ab", msg="all or none"): int,
            Inclusive("b", "ab", msg="all or none"): int,
        },
    )
    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1})
    assert caught.value.errors[0].error_message == "all or none"


def test_exclusive_required_demands_exactly_one() -> None:
    """Exclusive(required=True) makes an empty group an error (issue #115)."""
    schema = Schema(
        {
            Exclusive("project_id", "p", required=True): int,
            Exclusive("project_name", "p", required=True): str,
        },
    )
    assert schema({"project_id": 1}) == {"project_id": 1}
    assert schema({"project_name": "x"}) == {"project_name": "x"}

    with pytest.raises(MultipleInvalid) as caught:
        schema({})

    error = caught.value.errors[0]
    assert isinstance(error, RequiredFieldInvalid)
    assert (
        error.error_message
        == "exactly one of ['project_id', 'project_name'] is required"
    )


def test_exclusive_required_still_rejects_more_than_one() -> None:
    """A required exclusive group still forbids two keys at once."""
    schema = Schema(
        {
            Exclusive("a", "ab", required=True): int,
            Exclusive("b", "ab", required=True): int,
        },
    )
    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1, "b": 2})
    assert isinstance(caught.value.errors[0], ExclusiveInvalid)


def test_exclusive_default_fills_an_empty_group() -> None:
    """Exclusive(default=...) fills its member when the group is empty (issue #245)."""
    schema = Schema(
        {
            Exclusive("foo", "g", default=42): int,
            Exclusive("bar", "g"): int,
        },
    )
    assert schema({}) == {"foo": 42}
    assert schema({"foo": 23}) == {"foo": 23}
    assert schema({"bar": 23}) == {"bar": 23}


def test_exclusive_default_is_validated_through_the_value_schema() -> None:
    """A group default is coerced/validated like any default."""
    schema = Schema(
        {
            Exclusive("foo", "g", default="7"): Coerce(int),
            Exclusive("bar", "g"): int,
        },
    )
    assert schema({}) == {"foo": 7}


def test_exclusive_default_beats_required() -> None:
    """A default satisfies the group, so a required member raises no error."""
    schema = Schema(
        {
            Exclusive("foo", "g", required=True, default=9): int,
            Exclusive("bar", "g", required=True): int,
        },
    )
    assert schema({}) == {"foo": 9}


def test_exclusive_default_does_not_fire_when_another_member_present() -> None:
    """The group default only applies when the whole group is empty."""
    schema = Schema(
        {
            Exclusive("foo", "g", default=42): int,
            Exclusive("bar", "g"): int,
        },
    )
    # 'bar' is present, so the group is satisfied and 'foo' is not defaulted in.
    assert schema({"bar": 5}) == {"bar": 5}


def test_at_least_one_of_a_group_via_required_any() -> None:
    """Required(Any(...)) requires at least one of a group, allowing more (issue #126)."""
    schema = Schema({Required(Any("email", "phone")): str})
    assert schema({"email": "a@b.c"}) == {"email": "a@b.c"}
    # More than one is allowed (unlike Exclusive).
    assert schema({"email": "a@b.c", "phone": "123"}) == {
        "email": "a@b.c",
        "phone": "123",
    }

    with pytest.raises(MultipleInvalid) as caught:
        schema({})

    assert (
        caught.value.errors[0].error_message
        == "at least one of ['email', 'phone'] is required"
    )


# A group member is usually a literal key, but the marker takes any key schema,
# including an ``Any`` of names. Probatio counts such a key as one member,
# satisfied by any of the names it lists. voluptuous counts it as never present,
# which leaves ``Inclusive`` unsatisfiable and ``Exclusive`` a no-op, so this is a
# documented deviation (see the compatibility matrix) and is pinned here.
def test_an_any_key_is_one_inclusive_member_satisfied_by_any_name() -> None:
    """An Any key joins its group as a single member any of its names satisfies."""
    schema = Schema(
        {Inclusive(Any("hours", "minutes"), "d"): int, Inclusive("name", "d"): str}
    )

    assert schema({}) == {}
    assert schema({"hours": 1, "name": "tea"}) == {"hours": 1, "name": "tea"}
    assert schema({"minutes": 5, "name": "tea"}) == {"minutes": 5, "name": "tea"}
    # Both names of the one member still count as that single member.
    assert schema({"hours": 1, "minutes": 5, "name": "tea"}) == {
        "hours": 1,
        "minutes": 5,
        "name": "tea",
    }


@pytest.mark.parametrize("value", [{"hours": 1}, {"minutes": 5}, {"name": "tea"}])
def test_an_any_inclusive_member_alone_is_rejected(value: dict[str, object]) -> None:
    """Either side of the group alone breaks the all-or-none rule."""
    schema = Schema(
        {Inclusive(Any("hours", "minutes"), "d"): int, Inclusive("name", "d"): str}
    )
    with pytest.raises(MultipleInvalid) as caught:
        schema(value)
    assert isinstance(caught.value.errors[0], InclusiveInvalid)


def test_an_any_key_is_one_exclusive_member_that_excludes_the_others() -> None:
    """An Any key excludes the group's other members, but not its own names."""
    schema = Schema(
        {Exclusive(Any("hours", "minutes"), "d"): int, Exclusive("name", "d"): str}
    )

    assert schema({"hours": 1}) == {"hours": 1}
    assert schema({"name": "tea"}) == {"name": "tea"}
    # Two names of the same member are one member, so they do not collide.
    assert schema({"hours": 1, "minutes": 5}) == {"hours": 1, "minutes": 5}

    with pytest.raises(MultipleInvalid) as caught:
        schema({"hours": 1, "name": "tea"})
    assert isinstance(caught.value.errors[0], ExclusiveInvalid)


class _Field(StrEnum):
    """Keys as a ``StrEnum``, like an integration's action fields."""

    A = "a"
    B = "b"


class _LegacyField(str, Enum):  # noqa: UP042 - the pre-StrEnum spelling, on purpose
    """Keys as a ``(str, Enum)`` mixin, whose ``str()`` is the member name."""

    A = "a"
    B = "b"


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda a, b: {Required(Any(a, b)): int}, id="required_any"),
        pytest.param(
            lambda a, b: {
                Exclusive(a, "g", required=True): int,
                Exclusive(b, "g", required=True): int,
            },
            id="exclusive_required",
        ),
    ],
)
@pytest.mark.parametrize("field", [_Field, _LegacyField])
def test_group_message_shows_str_enum_keys_by_value(
    build: Callable[[str, str], dict[object, object]],
    field: type[_Field | _LegacyField],
) -> None:
    """String enum keys render in the message and placeholders like plain keys."""
    with pytest.raises(MultipleInvalid) as plain:
        Schema(build("a", "b"))({})
    with pytest.raises(MultipleInvalid) as enum:
        Schema(build(field.A, field.B))({})

    error = enum.value.errors[0]
    assert error.error_message == plain.value.errors[0].error_message
    assert all(type(key) is str for key in error.placeholders["keys"])


class _IntGroup(IntEnum):
    """A group name that is an enum member but not a string."""

    G = 1


@pytest.mark.parametrize(
    ("marker", "data"),
    [
        pytest.param(Exclusive, {"a": 1, "b": 2}, id="exclusive"),
        pytest.param(Inclusive, {"a": 1}, id="inclusive"),
    ],
)
@pytest.mark.parametrize("field", [_Field, _LegacyField])
def test_group_message_shows_str_enum_group_by_value(
    marker: type[Exclusive | Inclusive],
    data: dict[str, int],
    field: type[_Field | _LegacyField],
) -> None:
    """A string enum group name renders in the error like a plain string group."""
    with pytest.raises(MultipleInvalid) as plain:
        Schema({marker("a", "a"): int, marker("b", "a"): int})(data)
    with pytest.raises(MultipleInvalid) as enum:
        Schema({marker("a", field.A): int, marker("b", field.A): int})(data)

    error = enum.value.errors[0]
    expected = plain.value.errors[0]
    assert "'a'" in expected.msg
    assert error.msg == expected.msg
    assert error.error_message == expected.error_message
    assert type(error.placeholders["group"]) is str
    assert error.as_dict()["message"] == expected.as_dict()["message"]
    assert error.as_dict()["placeholders"] == {"group": "a"}


@pytest.mark.parametrize(
    ("marker", "data", "message"),
    [
        pytest.param(
            Exclusive,
            {"a": 1, "b": 2},
            "two or more values in the same group of exclusion 'to' at '<to>'",
            id="exclusive",
        ),
        pytest.param(
            Inclusive,
            {"a": 1},
            "some but not all values in the same group of inclusion 'to' at '<to>'",
            id="inclusive",
        ),
    ],
)
def test_group_message_names_a_str_enum_group_in_the_error_string(
    marker: type[Exclusive | Inclusive],
    data: dict[str, int],
    message: str,
) -> None:
    """``str(error)`` quotes a ``StrEnum`` group by its value, not its repr."""
    group = StrEnum("Argument", {"TO": "to"}).TO
    with pytest.raises(MultipleInvalid) as caught:
        Schema({marker("a", group): int, marker("b", group): int})(data)

    assert str(caught.value.errors[0]) == message


@pytest.mark.parametrize(
    ("marker", "data", "message"),
    [
        pytest.param(
            Exclusive,
            {"a": 1, "b": 2},
            "two or more values in the same group of exclusion <_IntGroup.G: 1>",
            id="exclusive",
        ),
        pytest.param(
            Inclusive,
            {"a": 1},
            "some but not all values in the same group of inclusion <_IntGroup.G: 1>",
            id="inclusive",
        ),
    ],
)
def test_group_message_keeps_a_non_string_group_as_given(
    marker: type[Exclusive | Inclusive],
    data: dict[str, int],
    message: str,
) -> None:
    """A group name that is not a string keeps its repr and its placeholder."""
    schema = Schema({marker("a", _IntGroup.G): int, marker("b", _IntGroup.G): int})
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    error = caught.value.errors[0]
    assert error.msg == message
    assert error.placeholders["group"] is _IntGroup.G


@pytest.mark.parametrize("field", [_Field, _LegacyField])
def test_str_enum_group_and_its_value_are_the_same_group(
    field: type[_Field | _LegacyField],
) -> None:
    """A string enum member and its plain value still name one group."""
    exclusive = Schema({Exclusive("a", field.A): int, Exclusive("b", "a"): int})
    assert exclusive({"a": 1}) == {"a": 1}
    with pytest.raises(MultipleInvalid) as caught:
        exclusive({"a": 1, "b": 2})
    assert len(caught.value.errors) == 1
    assert isinstance(caught.value.errors[0], ExclusiveInvalid)

    inclusive = Schema({Inclusive("a", field.A): int, Inclusive("b", "a"): int})
    assert inclusive({"a": 1, "b": 2}) == {"a": 1, "b": 2}
    with pytest.raises(MultipleInvalid) as caught:
        inclusive({"a": 1})
    assert len(caught.value.errors) == 1
    assert isinstance(caught.value.errors[0], InclusiveInvalid)


_GROUP_FAILURES = [
    pytest.param(
        lambda group: {Exclusive("a", group): int, Exclusive("b", group): int},
        {"a": 1, "b": 2},
        id="exclusive",
    ),
    pytest.param(
        lambda group: {Inclusive("a", group): int, Inclusive("b", group): int},
        {"a": 1},
        id="inclusive",
    ),
    pytest.param(
        lambda group: {
            Exclusive("a", group, required=True): int,
            Exclusive("b", group, required=True): int,
        },
        {},
        id="exclusive_required",
    ),
]


@pytest.mark.parametrize(("build", "data"), _GROUP_FAILURES)
@pytest.mark.parametrize(
    "group",
    [
        pytest.param("a", id="str"),
        pytest.param(_Field.A, id="str_enum"),
        pytest.param(_LegacyField.A, id="str_mixin_enum"),
    ],
)
def test_group_path_names_a_string_group_by_value(
    build: Callable[[object], dict[object, object]],
    data: dict[str, int],
    group: str,
) -> None:
    """A string enum group's path segment holds its value, like a plain string."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(build(group))(data)

    error = caught.value.errors[0]
    (segment,) = error.path
    assert type(segment) is VirtualPathComponent
    assert segment == group
    assert error.path == ["a"]
    assert str.__str__(segment) == "a"
    assert render_path(error.path) == "<a>"
    assert str(error).endswith(" at '<a>'")
    # ``as_dict`` drops the group segment; the group rides in the placeholders.
    assert error.as_dict()["path"] == []
    assert type(error.placeholders["group"]) is str
    assert error.placeholders["group"] == "a"


@pytest.mark.parametrize(("build", "data"), _GROUP_FAILURES)
@pytest.mark.parametrize(
    ("group", "segment", "rendered"),
    [
        pytest.param(_IntGroup.G, "1", "[<1>]", id="int_enum"),
        pytest.param(1, "1", "[<1>]", id="int"),
        pytest.param(("a", 1), "('a', 1)", "[<('a', 1)>]", id="tuple"),
    ],
)
def test_group_path_keeps_a_non_string_group_as_given(
    build: Callable[[object], dict[object, object]],
    data: dict[str, int],
    group: object,
    segment: str,
    rendered: str,
) -> None:
    """A group name that is not a string keeps the ``str()`` of it as its segment."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(build(group))(data)

    error = caught.value.errors[0]
    assert error.path == [segment]
    assert type(error.path[0]) is VirtualPathComponent
    assert render_path(error.path) == rendered
    assert str(error).endswith(f" at '{rendered}'")
    assert error.as_dict()["path"] == []
