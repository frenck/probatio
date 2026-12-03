"""Tests for schema markers."""

from __future__ import annotations

import copy
import pickle

import pytest

from probatio import (
    UNDEFINED,
    Exclusive,
    Extra,
    Inclusive,
    Invalid,
    MultipleInvalid,
    Optional,
    Remove,
    Required,
    Schema,
    Secret,
    Self,
)
from probatio.markers import Undefined, default_factory


def test_marker_wraps_the_key_schema() -> None:
    """A marker keeps the underlying key as .schema and renders as it."""
    marker = Required("name")
    assert marker.schema == "name"
    assert str(marker) == "name"
    assert repr(marker) == repr("name")


def test_marker_equals_the_bare_key_both_ways() -> None:
    """A marker compares equal to its bare key from either side."""
    marker = Optional("port")
    key = "port"
    assert marker == key
    # Reflected: str.__eq__ defers, so the marker's __eq__ must answer.
    assert key == marker


def test_markers_match_when_their_keys_match() -> None:
    """Two markers are equal when they wrap the same key, regardless of kind."""
    assert Required("name") == Optional("name")
    assert hash(Required("name")) == hash("name")


def test_marker_is_interchangeable_as_a_dict_key() -> None:
    """A marker hashes like its key, so it indexes the same dict slot."""
    mapping = {Required("name"): 1}
    assert mapping["name"] == 1
    assert "name" in mapping


def test_description_is_writable() -> None:
    """description is a plain attribute that downstream code can set."""
    marker = Optional("name")
    marker.description = "the friendly name"
    assert marker.description == "the friendly name"


def test_description_holds_structured_data() -> None:
    """description may hold any value, not only a string (voluptuous parity).

    Home Assistant stuffs a dict like ``{"suggested_value": ...}`` into a marker's
    description, so the type must stay as permissive as voluptuous left it.
    """
    marker = Optional("name", description={"suggested_value": 42})
    assert marker.description == {"suggested_value": 42}
    marker.description = {"suggested_value": "later"}
    assert marker.description["suggested_value"] == "later"


def test_copy_yields_an_independent_marker() -> None:
    """copy.copy gives an equal but separate marker that can be mutated."""
    marker = Optional("name")
    clone = copy.copy(marker)
    assert clone == marker
    assert clone is not marker
    clone.schema = "other"
    assert marker.schema == "name"


def test_required_default_is_undefined_by_default() -> None:
    """A required key has no default unless one is given."""
    assert Required("name").default is UNDEFINED


def test_optional_wraps_a_plain_default_in_a_callable() -> None:
    """A plain default value is exposed as a zero-argument callable."""
    marker = Optional("port", default=8080)
    assert marker.default is not UNDEFINED
    assert marker.default() == 8080


def test_optional_passes_a_callable_default_through() -> None:
    """A callable default is kept as-is and used as the factory."""
    marker = Optional("items", default=list)
    assert marker.default() == []


def test_remove_markers_are_distinct_keys() -> None:
    """Remove markers compare by identity, so several can coexist in a dict."""
    mapping = {Remove(str): 1, Remove(int): 2}
    assert len(mapping) == 2
    assert Remove(str) != Remove(str)
    assert "Remove(" in repr(Remove(str))


def test_remove_does_not_compare_equal_to_its_own_key() -> None:
    """A Remove compares by identity, so it is unequal to the key it wraps.

    A documented deviation: voluptuous compares a Remove to its underlying key
    while hashing it by identity, which breaks the hash/equality contract. Nothing
    in schema building leans on the comparison, so probatio keeps both by identity.
    """
    marker = Remove("b")
    key = "b"
    assert marker != key
    # Reflected: str.__eq__ defers, so the marker's __eq__ answers here too.
    assert key != marker
    assert marker != Required("b")


def test_default_factory_handles_each_case() -> None:
    """default_factory returns UNDEFINED, the callable, or a value factory."""
    assert default_factory(UNDEFINED) is UNDEFINED
    assert default_factory(str)() == ""
    assert default_factory(5)() == 5


def test_undefined_has_a_readable_repr() -> None:
    """The undefined sentinel renders clearly for debugging."""
    assert isinstance(UNDEFINED, Undefined)
    assert repr(UNDEFINED) == "<undefined>"
    assert str(UNDEFINED) == "<undefined>"


def test_undefined_is_truthy() -> None:
    """The undefined sentinel is truthy, as the voluptuous one is."""
    assert bool(UNDEFINED) is True


def test_calling_undefined_returns_the_singleton() -> None:
    """``Undefined()`` with no arguments returns ``UNDEFINED`` itself."""
    assert Undefined() is UNDEFINED


def test_undefined_looks_up_its_member_by_value() -> None:
    """Called with a value, ``Undefined`` still does the enum member lookup."""
    assert Undefined("undefined") is UNDEFINED
    with pytest.raises(ValueError, match="not a valid Undefined"):
        Undefined("something else")


def test_undefined_keeps_its_identity_through_copy_and_pickle() -> None:
    """Copy, deepcopy and a pickle round trip all return ``UNDEFINED`` itself."""
    assert copy.copy(UNDEFINED) is UNDEFINED
    assert copy.deepcopy(UNDEFINED) is UNDEFINED
    assert pickle.loads(pickle.dumps(UNDEFINED)) is UNDEFINED  # noqa: S301


def test_a_deep_copied_marker_still_fills_its_default() -> None:
    """A deep copy of an ``Optional`` with a default still fills it in."""
    schema = Schema(copy.deepcopy({Optional("a", default=1): int}))

    assert schema({}) == {"a": 1}


def test_a_deep_copied_marker_without_a_default_still_has_none() -> None:
    """A deep copy of a default-less ``Optional`` still leaves the key out."""
    marker = copy.deepcopy(Optional("a"))

    assert marker.default is UNDEFINED
    assert Schema({marker: int})({}) == {}


def test_a_pickled_marker_still_fills_its_default() -> None:
    """A pickled ``Required`` with a default fills it in after loading."""
    # A plain value default is wrapped in a local lambda, which cannot pickle, so
    # this uses a callable default (``list``), which can.
    marker = pickle.loads(pickle.dumps(Required("a", default=list)))  # noqa: S301

    assert Schema({marker: list})({}) == {"a": []}


def test_a_pickled_marker_without_a_default_still_requires_the_key() -> None:
    """A pickled default-less ``Required`` still reports the missing key."""
    marker = pickle.loads(pickle.dumps(Required("a")))  # noqa: S301

    assert marker.default is UNDEFINED
    with pytest.raises(MultipleInvalid, match="required key not provided"):
        Schema({marker: str})({})


def test_extra_is_a_callable_sentinel_with_a_readable_repr() -> None:
    """Extra is callable (so codecs treat it as a catch-all) and reads as 'Extra'."""
    assert callable(Extra)
    assert repr(Extra) == "Extra"


def test_markers_sort_by_their_underlying_key() -> None:
    """A list of markers sorts alphabetically by key, matching voluptuous."""
    foo = Required("foo")
    bar = Required("bar")
    assert sorted([foo, bar]) == [bar, foo]


def test_a_marker_orders_against_a_bare_key() -> None:
    """A marker compares against a plain value by its underlying key."""
    assert Optional("classification") < "name"
    assert not Required("zebra") < "name"


def test_secret_marker_has_a_readable_repr() -> None:
    """A Secret marker renders as Secret(<key>)."""
    from probatio import Secret  # noqa: PLC0415

    assert repr(Secret("password")) == "Secret('password')"


def test_resolve_key_reads_a_nested_secret_chain() -> None:
    """resolve_key walks Optional(Secret(key)) into its facets."""
    from probatio import Secret  # noqa: PLC0415
    from probatio.markers import resolve_key  # noqa: PLC0415

    facets = resolve_key(Optional(Secret("password"), default="x"))
    assert facets.key == "password"
    assert isinstance(facets.marker, Optional)
    assert facets.secret is True


def test_resolve_key_rejects_two_presence_markers() -> None:
    """A chain with two presence markers is a contradiction and is refused."""
    import pytest  # noqa: PLC0415

    from probatio import SchemaError, Secret  # noqa: PLC0415
    from probatio.markers import resolve_key  # noqa: PLC0415

    with pytest.raises(SchemaError, match="two presence markers"):
        resolve_key(Required(Optional("name")))

    # A bare Secret carries no presence marker of its own.
    assert resolve_key(Secret("name")).marker is None


@pytest.mark.parametrize("sentinel", [Self, Extra], ids=["Self", "Extra"])
def test_sentinels_keep_their_identity_through_copy_and_pickle(
    sentinel: object,
) -> None:
    """Copy, deepcopy and a pickle round trip all return the singleton."""
    assert copy.copy(sentinel) is sentinel
    assert copy.deepcopy(sentinel) is sentinel
    assert pickle.loads(pickle.dumps(sentinel)) is sentinel  # noqa: S301


def test_a_deep_copied_recursive_schema_still_validates() -> None:
    """A deep copy of a ``Self`` schema definition still recurses."""
    schema = Schema(copy.deepcopy({"children": [Self]}))

    assert schema({"children": [{"children": []}]}) == {"children": [{"children": []}]}
    with pytest.raises(MultipleInvalid, match="children"):
        schema({"children": [{"children": "no"}]})


def test_a_deep_copied_extra_schema_still_means_extra_keys() -> None:
    """A deep copy of ``{Extra: object}`` still accepts any key."""
    schema = Schema(copy.deepcopy({Extra: object}))

    assert schema({"anything": 1}) == {"anything": 1}


class _TaggedRequired(Required):
    """A ``Required`` carrying extra metadata, the way applications subclass it."""

    def __init__(self, key: str, msg: str | None = None, *, tag: str = "") -> None:
        """Store the tag beside the usual marker state."""
        super().__init__(key, msg=msg)
        self.tag = tag


class _TaggedOptional(Optional):
    """An ``Optional`` carrying extra metadata, the way applications subclass it."""

    def __init__(self, key: str, default: object = UNDEFINED, *, tag: str = "") -> None:
        """Store the tag beside the usual marker state."""
        super().__init__(key, default=default)
        self.tag = tag


class _TaggedInclusive(Inclusive):
    """An ``Inclusive`` subclass; it must keep its group."""


class _TaggedExclusive(Exclusive):
    """An ``Exclusive`` subclass; it must keep its group."""


def _outcome(schema: Schema, data: dict[str, object]) -> object:
    """Return the validated value, or the error text, for comparing two schemas."""
    try:
        return schema(data)
    except Invalid as error:
        return str(error)


@pytest.mark.parametrize("schema_required", [False, True])
@pytest.mark.parametrize(
    "data",
    [{}, {"name": "x"}, {"name": 1}, {"name": "x", "port": "80"}, {"port": 80}],
)
def test_presence_subclasses_validate_like_their_base(
    schema_required: bool,  # noqa: FBT001
    data: dict[str, object],
) -> None:
    """A Required or Optional subclass gives exactly what its base gives."""
    base = Schema(
        {Required("name", msg="name please"): str, Optional("port", default=8): int},
        required=schema_required,
    )
    subclassed = Schema(
        {
            _TaggedRequired("name", msg="name please", tag="t"): str,
            _TaggedOptional("port", default=8, tag="t"): int,
        },
        required=schema_required,
    )
    assert _outcome(subclassed, data) == _outcome(base, data)


def test_subclassed_group_markers_keep_their_groups() -> None:
    """Subclasses of Inclusive and Exclusive still enforce their groups."""
    inclusive = Schema(
        {_TaggedInclusive("lat", "spot"): float, _TaggedInclusive("lon", "spot"): float}
    )
    with pytest.raises(MultipleInvalid, match="inclusion"):
        inclusive({"lat": 1.0})

    exclusive = Schema(
        {_TaggedExclusive("ip", "host"): str, _TaggedExclusive("name", "host"): str}
    )
    with pytest.raises(MultipleInvalid, match="exclusion"):
        exclusive({"ip": "a", "name": "b"})


def test_presence_subclass_around_a_secret_still_redacts() -> None:
    """A subclass wrapping another marker resolves the whole chain."""
    schema = Schema({_TaggedOptional(Secret("password")): int})  # type: ignore[arg-type]
    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": "hunter2"})
    assert caught.value.errors[0].secret
