"""Building a Schema from a TypedDict.

A TypedDict is a plain dict at runtime, so a TypedDictSchema validates a mapping
against the TypedDict's fields and returns the validated mapping unchanged (typed
as the TypedDict, with nothing constructed). The annotation mapping is shared with
the dataclass builder.
"""

from __future__ import annotations

import sys
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Annotated, Never, NotRequired, Required, TypedDict

import pytest
import typing_extensions

from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    Any,
    DataclassSchema,
    Key,
    Range,
    Schema,
    TypedDictSchema,
    Unordered,
    create_typeddict_schema,
    to_json_schema,
)
from probatio.error import ExtraKeysInvalid, MultipleInvalid, SchemaError
from probatio.humanize import humanize_error


class Config(TypedDict):
    """A closed TypedDict with two required fields."""

    port: int
    host: str


def test_validates_and_returns_a_plain_dict() -> None:
    """A valid mapping passes and comes back as an unchanged plain dict."""
    result = TypedDictSchema(Config)({"port": 8080, "host": "nas"})
    assert result == {"port": 8080, "host": "nas"}
    assert type(result) is dict


def test_field_type_is_validated() -> None:
    """A wrong-typed field is reported at its key."""
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(Config)({"port": "no", "host": "x"})
    assert caught.value.errors[0].path == ["port"]


def test_missing_required_key_is_reported() -> None:
    """A required key absent from the data fails."""
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(Config)({"port": 1})
    assert caught.value.errors[0].path == ["host"]


def test_unknown_key_is_rejected_by_default() -> None:
    """A TypedDict is closed, so an unknown key is rejected."""
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(Config)({"port": 1, "host": "x", "extra": 1})
    assert isinstance(caught.value.errors[0], ExtraKeysInvalid)


def test_extra_keys_can_be_allowed() -> None:
    """An explicit extra policy passes through to the schema."""
    result = TypedDictSchema(Config, extra=ALLOW_EXTRA)(
        {"port": 1, "host": "x", "extra": 2},
    )
    assert result == {"port": 1, "host": "x", "extra": 2}


class Partial(TypedDict, total=False):
    """A total=False TypedDict, with one field forced required."""

    a: int
    b: Required[str]


def test_total_false_and_required_are_honored() -> None:
    """total=False makes keys optional; Required[...] forces one back to required."""
    schema = TypedDictSchema(Partial)
    assert schema({"b": "x"}) == {"b": "x"}  # a is optional
    assert schema({"a": 1, "b": "x"}) == {"a": 1, "b": "x"}

    with pytest.raises(MultipleInvalid) as caught:
        schema({"a": 1})  # b is required
    assert caught.value.errors[0].path == ["b"]


class Mixed(TypedDict):
    """A total TypedDict with one NotRequired field."""

    x: int
    y: NotRequired[str]


def test_not_required_makes_a_field_optional() -> None:
    """NotRequired[...] makes a field optional in an otherwise total TypedDict."""
    assert TypedDictSchema(Mixed)({"x": 1}) == {"x": 1}


class _TotalBase(TypedDict):
    """A total base: its field is required."""

    a: int


class InheritsIntoPartial(_TotalBase, total=False):
    """A total=False child of a total base: b is optional, a stays required."""

    b: str


def test_required_field_inherited_into_a_partial_child_stays_required() -> None:
    """A required base field keeps its presence under a total=False child."""
    schema = TypedDictSchema(InheritsIntoPartial)
    assert schema({"a": 1}) == {"a": 1}  # b is optional
    with pytest.raises(MultipleInvalid) as caught:
        schema({"b": "x"})  # a is inherited-required, not optional
    assert caught.value.errors[0].path == ["a"]


class _PartialBase(TypedDict, total=False):
    """A total=False base: its field is optional."""

    x: int


class InheritsIntoTotal(_PartialBase):
    """A total child of a total=False base: y is required, x stays optional."""

    y: int


def test_optional_field_inherited_into_a_total_child_stays_optional() -> None:
    """An optional base field keeps its presence under a total child."""
    schema = TypedDictSchema(InheritsIntoTotal)
    assert schema({"y": 1}) == {"y": 1}  # x is inherited-optional, not required
    with pytest.raises(MultipleInvalid) as caught:
        schema({"x": 1})  # y is required
    assert caught.value.errors[0].path == ["y"]


class Inner(TypedDict):
    """A nested TypedDict."""

    n: int


class Outer(TypedDict):
    """A TypedDict with a nested TypedDict and a typed container."""

    inner: Inner
    tags: list[str]


def test_nested_typeddict_and_container_elements() -> None:
    """A nested TypedDict and a container element type both validate, with paths."""
    schema = TypedDictSchema(Outer)
    assert schema({"inner": {"n": 5}, "tags": ["a", "b"]}) == {
        "inner": {"n": 5},
        "tags": ["a", "b"],
    }

    with pytest.raises(MultipleInvalid) as caught:
        schema({"inner": {"n": "bad"}, "tags": []})
    assert caught.value.errors[0].path == ["inner", "n"]


class Node(TypedDict):
    """A recursive TypedDict (a tree node)."""

    value: int
    children: list[Node]


def test_recursive_typeddict() -> None:
    """A self-referential TypedDict validates all the way down."""
    result = TypedDictSchema(Node)(
        {"value": 1, "children": [{"value": 2, "children": []}]},
    )
    assert result == {"value": 1, "children": [{"value": 2, "children": []}]}


def test_key_required_has_no_default_to_keep() -> None:
    """A TypedDict field has no default, so Key(required=True) only demands the key."""

    class Cfg(TypedDict):
        mode: Annotated[NotRequired[str], Key(required=True)]

    schema = TypedDictSchema(Cfg)
    assert schema({"mode": "manual"}) == {"mode": "manual"}
    with pytest.raises(MultipleInvalid, match="required key not provided"):
        schema({})


def test_additional_constraints_layer_onto_a_field() -> None:
    """A per-field constraint runs after the type check."""
    schema = TypedDictSchema(Config, {"port": Range(min=1, max=65535)})
    assert schema({"port": 80, "host": "x"}) == {"port": 80, "host": "x"}
    with pytest.raises(MultipleInvalid):
        schema({"port": 70000, "host": "x"})


def test_additional_constraints_reject_an_unknown_field() -> None:
    """A constraint keyed by a name that is not a field would never run."""
    with pytest.raises(SchemaError, match="no such field"):
        TypedDictSchema(Config, {"prot": Range(min=1)})


def test_annotated_inline_validator_on_a_field() -> None:
    """An Annotated field carries its own validator, like the dataclass builder."""

    class Bounded(TypedDict):
        """A field with an inline Range."""

        count: Annotated[int, Range(min=0)]

    assert TypedDictSchema(Bounded)({"count": 3}) == {"count": 3}
    with pytest.raises(MultipleInvalid):
        TypedDictSchema(Bounded)({"count": -1})


def test_create_typeddict_schema_rejects_a_non_typeddict() -> None:
    """A type that is not a TypedDict is a schema definition error."""
    with pytest.raises(SchemaError, match="TypedDict"):
        create_typeddict_schema(dict)


def test_unresolvable_annotation_is_a_schema_error() -> None:
    """A TypedDict whose annotation cannot be resolved fails cleanly, not NameError."""

    class Broken(TypedDict):
        """A field referring to a name that does not exist."""

        x: DoesNotExist  # type: ignore[name-defined]  # noqa: F821

    with pytest.raises(SchemaError, match="cannot resolve type hints"):
        TypedDictSchema(Broken)


def test_functional_form_matches_the_class() -> None:
    """create_typeddict_schema builds the same validator as the class."""
    assert create_typeddict_schema(Config)({"port": 1, "host": "x"}) == {
        "port": 1,
        "host": "x",
    }


def test_construct_returns_trusted_data_unchanged() -> None:
    """construct() returns trusted input as the TypedDict, with no validation."""

    class Movie(TypedDict):
        title: str
        year: int

    schema = TypedDictSchema(Movie)
    data = {"title": "x", "year": "not-an-int"}  # wrong type, but trusted
    assert schema.construct(data) == {"title": "x", "year": "not-an-int"}

    with pytest.raises(MultipleInvalid):
        schema(data)  # validation would reject it


# --- Key field metadata (ADR-013) ----------------------------------------------


def test_key_secret_redacts_on_a_typeddict() -> None:
    """Key(secret=True) redacts the field's value in errors on a TypedDict."""

    class Login(TypedDict):
        user: str
        password: Annotated[str, Key(secret=True)]

    data = {"user": "bob", "password": 123}
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(Login)(data)
    assert "<redacted>" in humanize_error(data, caught.value)


def test_key_alias_multiple_names_on_a_typeddict() -> None:
    """Key(alias=[...]) accepts several names, emitting the field name."""

    class Cfg(TypedDict):
        user_name: Annotated[str, Key(alias=["user-name", "userName"])]

    schema = create_typeddict_schema(Cfg)
    assert schema({"user-name": "ada"}) == {"user_name": "ada"}
    assert schema({"userName": "eve"}) == {"user_name": "eve"}


def test_key_forbidden_needs_no_default_on_a_typeddict() -> None:
    """A TypedDict constructs nothing, so a Forbidden field needs no default."""

    class Payload(TypedDict):
        name: str
        server_set: Annotated[str, Key(forbidden=True)]

    schema = create_typeddict_schema(Payload)
    assert schema({"name": "x"}) == {"name": "x"}
    with pytest.raises(MultipleInvalid):
        schema({"name": "x", "server_set": "nope"})


def test_key_exclusive_group_on_a_typeddict() -> None:
    """Key(exclusive=group) allows at most one group member on a TypedDict."""

    class Auth(TypedDict):
        token: NotRequired[Annotated[str, Key(exclusive="auth")]]
        secret: NotRequired[Annotated[str, Key(exclusive="auth")]]

    schema = create_typeddict_schema(Auth)
    assert schema({"token": "t"}) == {"token": "t"}
    with pytest.raises(MultipleInvalid):
        schema({"token": "t", "secret": "s"})


def test_required_qualifier_inside_annotated_is_honored() -> None:
    """Required/NotRequired work inside Annotated, not only as the outer wrapper."""

    class NotReq(TypedDict):
        x: Annotated[NotRequired[int], Key(secret=True)]

    schema = create_typeddict_schema(NotReq)
    assert schema({}) == {}  # NotRequired honored despite being inside Annotated
    with pytest.raises(MultipleInvalid):
        schema({"x": "bad"})  # value schema still validates the inner type

    class Req(TypedDict, total=False):
        x: Annotated[Required[int], Key(secret=True)]

    req = create_typeddict_schema(Req)
    with pytest.raises(MultipleInvalid):
        req({})  # Required honored inside Annotated, in a total=False TypedDict
    assert req({"x": 5}) == {"x": 5}


# --- the extra-key policy propagates into nested schemas ----------------------


class _XTDInner(TypedDict):
    """A nested TypedDict, to prove the policy reaches one level down."""

    a: int


class _XTDOuter(TypedDict):
    """A TypedDict holding a nested TypedDict."""

    inner: _XTDInner


class _XTDStrictInner(TypedDict):
    """A TypedDict pinned strict by a Key(extra=...) on its field."""

    b: int


class _XTDMixed(TypedDict):
    """A loose schema with one field pinned strict via Key(extra=PREVENT_EXTRA)."""

    loose: _XTDInner
    strict: Annotated[_XTDStrictInner, Key(extra=PREVENT_EXTRA)]


def test_extra_recurses_into_a_nested_typeddict() -> None:
    """REMOVE_EXTRA drops an unknown key inside a nested TypedDict."""
    result = TypedDictSchema(_XTDOuter, extra=REMOVE_EXTRA)({"inner": {"a": 1, "j": 2}})
    assert result == {"inner": {"a": 1}}


def test_nested_typeddict_extra_default_still_rejects() -> None:
    """The default (PREVENT_EXTRA) still raises on a nested unknown key."""
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(_XTDOuter)({"inner": {"a": 1, "j": 2}})
    (error,) = caught.value.errors
    assert error.path == ["inner", "j"]


def test_key_extra_pins_a_strict_nested_typeddict() -> None:
    """Key(extra=PREVENT_EXTRA) keeps one nested TypedDict strict under a loose parent."""
    data = {"loose": {"a": 1, "j": 2}, "strict": {"b": 1, "j": 3}}
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(_XTDMixed, extra=REMOVE_EXTRA)(data)
    (error,) = caught.value.errors
    assert error.path == ["strict", "j"]


# --- typing_extensions TypedDicts and PEP 728 ---------------------------------


class _Extended(typing_extensions.TypedDict):
    """A TypedDict from typing_extensions, with its own qualifiers."""

    port: int
    host: typing_extensions.NotRequired[str]
    tag: typing_extensions.ReadOnly[typing_extensions.NotRequired[int]]


class _OpenItems(typing_extensions.TypedDict, extra_items=int):
    """Extra keys are allowed, each holding an int (PEP 728)."""

    name: str


class _OpenItemsChild(_OpenItems):
    """Declares nothing itself, so it inherits ``extra_items=int``."""

    label: NotRequired[str]


class _Closed(typing_extensions.TypedDict, closed=True):
    """No keys beyond its fields (PEP 728)."""

    name: str


class _ClosedChild(_Closed):
    """Declares nothing itself, so it stays closed."""


class _Loose(typing_extensions.TypedDict, closed=False):
    """Explicitly open: extra keys pass as they are."""

    name: str


class _Undeclared(typing_extensions.TypedDict):
    """A typing_extensions TypedDict that says nothing about extra keys."""

    name: str


class _UndeclaredChild(_Undeclared):
    """Inherits nothing to say either."""


class _NeverItems(typing_extensions.TypedDict, extra_items=Never):
    """``extra_items=Never`` is ``closed=True`` spelled another way."""

    name: str


class _GenericItems[T](typing_extensions.TypedDict, extra_items=list[T]):
    """Extra keys hold a list of the type argument."""

    name: T


class _NoneItems(typing_extensions.TypedDict, extra_items=None):
    """``extra_items=None``: every extra value must be None."""

    name: str


class _ReadOnlyNeverItems(
    typing_extensions.TypedDict, extra_items=typing_extensions.ReadOnly[Never]
):
    """``Never`` under ``ReadOnly`` still admits no extra key."""

    name: str


class _ItemsOf[T](typing_extensions.TypedDict, extra_items=T):
    """Extra keys hold the type argument itself, ``Never`` included."""

    name: str


class _NamedItems(typing_extensions.TypedDict, extra_items="int"):
    """``extra_items`` written as a string, resolved like a field annotation."""

    name: str


class _ParamItems[T](typing_extensions.TypedDict, extra_items="list[T]"):
    """A string ``extra_items`` naming the class's own type parameter."""

    name: str


class _TreeItems(typing_extensions.TypedDict, extra_items="_TreeItems"):
    """Every extra key holds another ``_TreeItems``: a recursive declaration."""

    name: str


class _ForwardItems(typing_extensions.TypedDict, extra_items="_LaterItems"):
    """``extra_items`` naming a class defined further down."""

    name: str


class _LaterItems(typing_extensions.TypedDict):
    """The value type ``_ForwardItems`` refers to before it exists."""

    size: int


class _MissingItems(typing_extensions.TypedDict, extra_items="_NoSuchItems"):  # noqa: F821 - never defined, on purpose
    """``extra_items`` naming something that never exists."""

    name: str


class _PolicyNode(typing_extensions.TypedDict, extra_items=int):
    """Open itself, but its child is pinned strict by ``Key(extra=...)``."""

    name: str
    child: NotRequired[Annotated[_PolicyNode, Key(extra=PREVENT_EXTRA)]]


_LegacyT = typing.TypeVar("_LegacyT")


class _GenericParent[T](typing_extensions.TypedDict):
    """A generic TypedDict, inherited from below."""

    value: typing_extensions.ReadOnly[T]


class _NarrowedChild[U](_GenericParent[object]):
    """Inherits a parameterized generic TypedDict, which is refused."""

    value: U


class _BoundChild(_GenericParent[int]):
    """Inherits ``_GenericParent`` with its parameter bound, which is refused."""


class _LegacyChild(_GenericParent[int], typing.Generic[_LegacyT]):  # noqa: UP046 - the spelling under test
    """The ``Generic``-style spelling of a refused base."""

    label: _LegacyT


class _GrandChild(_BoundChild):
    """Inherits a refused class bare, which is refused too."""


class _HoldsBoundChild(TypedDict):
    """Nests a refused TypedDict as a field."""

    child: _BoundChild


@dataclass
class _HoldsOpen:
    """A dataclass with a PEP 728 TypedDict field."""

    items: _OpenItems


def test_typing_extensions_typeddict_is_accepted() -> None:
    """A typing_extensions TypedDict validates like a typing one, qualifiers included."""
    schema = TypedDictSchema(_Extended)
    assert schema({"port": 1}) == {"port": 1}
    assert schema({"port": 1, "host": "h", "tag": 2}) == {
        "port": 1,
        "host": "h",
        "tag": 2,
    }
    with pytest.raises(MultipleInvalid) as caught:
        schema({"port": 1, "tag": "x"})
    assert caught.value.errors[0].path == ["tag"]
    assert create_typeddict_schema(_Extended)({"port": 2}) == {"port": 2}


def test_typing_extensions_typeddict_as_a_field() -> None:
    """A typing_extensions TypedDict nested in a dataclass validates as a mapping."""

    @dataclass
    class Holder:
        config: _Extended

    assert DataclassSchema(Holder)({"config": {"port": 1}}).config == {"port": 1}
    with pytest.raises(MultipleInvalid) as caught:
        DataclassSchema(Holder)({"config": {"port": "x"}})
    assert caught.value.errors[0].path == ["config", "port"]


def test_typeddict_without_typing_extensions_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With typing_extensions never imported, a typing TypedDict still works."""
    monkeypatch.delitem(sys.modules, "typing_extensions")
    assert TypedDictSchema(Config)({"port": 1, "host": "x"}) == {"port": 1, "host": "x"}
    with pytest.raises(SchemaError, match="expects a TypedDict type"):
        create_typeddict_schema(int)


def test_extra_items_validates_each_extra_value() -> None:
    """``extra_items=int`` keeps extra keys and checks each value is an int."""
    schema = TypedDictSchema(_OpenItems)
    assert schema({"name": "a", "x": 1, "y": 2}) == {"name": "a", "x": 1, "y": 2}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": "a", "x": "one"})
    assert caught.value.errors[0].path == ["x"]


def test_extra_items_does_not_capture_a_declared_field() -> None:
    """A declared field is checked against its own type, never against extra_items."""
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(_OpenItems)({"name": 1})
    assert caught.value.errors[0].path == ["name"]
    assert "expected str" in str(caught.value)


def test_extra_items_is_inherited() -> None:
    """A subclass that declares nothing keeps its base's extra_items."""
    schema = TypedDictSchema(_OpenItemsChild)
    assert schema({"name": "a", "label": "b", "x": 1}) == {
        "name": "a",
        "label": "b",
        "x": 1,
    }
    with pytest.raises(MultipleInvalid):
        schema({"name": "a", "x": "one"})


def test_extra_items_of_a_generic_typeddict_takes_the_argument() -> None:
    """``extra_items=list[T]`` on ``_GenericItems[int]`` checks extra lists of ints."""
    schema = TypedDictSchema(_GenericItems[int])
    assert schema({"name": 1, "x": [1]}) == {"name": 1, "x": [1]}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": 1, "x": ["a"]})
    assert caught.value.errors[0].path == ["x", 0]


@pytest.mark.parametrize(
    "typeddict",
    [
        _Closed,
        _ClosedChild,
        _NeverItems,
        _ReadOnlyNeverItems,
        _ItemsOf[Never],
        _Undeclared,
        _UndeclaredChild,
    ],
)
def test_closed_and_undeclared_typeddicts_reject_extra_keys(typeddict: type) -> None:
    """``closed=True``, an ``extra_items`` of ``Never``, and no declaration reject extras."""
    schema = TypedDictSchema(typeddict)
    assert schema({"name": "a"}) == {"name": "a"}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": "a", "x": 1})
    assert isinstance(caught.value.errors[0], ExtraKeysInvalid)


def test_extra_items_none_admits_only_none() -> None:
    """``extra_items=None`` keeps an extra key holding None and rejects any other."""
    schema = TypedDictSchema(_NoneItems)
    assert schema({"name": "a", "x": None}) == {"name": "a", "x": None}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": "a", "x": 1})
    assert caught.value.errors[0].path == ["x"]


def test_extra_items_of_a_generic_typeddict_can_be_the_argument_itself() -> None:
    """``extra_items=T`` on ``_ItemsOf[int]`` checks each extra value is an int."""
    schema = TypedDictSchema(_ItemsOf[int])
    assert schema({"name": "a", "x": 1}) == {"name": "a", "x": 1}
    with pytest.raises(MultipleInvalid):
        schema({"name": "a", "x": "one"})


@pytest.mark.parametrize(
    ("typeddict", "good", "bad"),
    [
        (_NamedItems, 1, "one"),
        (_ParamItems[int], [1], ["one"]),
        (_ForwardItems, {"size": 1}, {"size": "one"}),
    ],
)
def test_string_extra_items_resolves_like_a_field(
    typeddict: type, good: object, bad: object
) -> None:
    """A string ``extra_items`` resolves in the class's module and type parameters."""
    schema = TypedDictSchema(typeddict)
    assert schema({"name": "a", "x": good}) == {"name": "a", "x": good}
    with pytest.raises(MultipleInvalid):
        schema({"name": "a", "x": bad})


def test_recursive_string_extra_items_refers_back_to_the_class() -> None:
    """``extra_items="_TreeItems"`` validates each extra value as a nested tree."""
    schema = TypedDictSchema(_TreeItems)
    tree = {"name": "a", "x": {"name": "b", "y": {"name": "c"}}}
    assert schema(tree) == tree
    with pytest.raises(MultipleInvalid) as caught:
        schema({"name": "a", "x": {"name": "b", "y": {"name": 1}}})
    assert caught.value.errors[0].path == ["x", "y", "name"]


def test_extra_items_that_does_not_resolve_is_refused() -> None:
    """A string ``extra_items`` naming nothing is a SchemaError naming the class."""
    with pytest.raises(
        SchemaError, match=r"extra_items of '_MissingItems': .*resolved"
    ):
        TypedDictSchema(_MissingItems)


def test_key_extra_on_a_recursive_field_builds_under_its_own_policy() -> None:
    """A recursive field pinned by ``Key(extra=...)`` does not reuse the open schema."""
    schema = TypedDictSchema(_PolicyNode)
    assert schema({"name": "a", "x": 1, "child": {"name": "b"}}) == {
        "name": "a",
        "x": 1,
        "child": {"name": "b"},
    }
    for nested in (
        {"name": "b", "x": 1},
        {"name": "b", "child": {"name": "c", "x": 1}},
    ):
        with pytest.raises(MultipleInvalid) as caught:
            schema({"name": "a", "child": nested})
        assert isinstance(caught.value.errors[0], ExtraKeysInvalid)


@pytest.mark.parametrize(
    "typeddict",
    [_NarrowedChild, _NarrowedChild[int], _BoundChild, _LegacyChild[str], _GrandChild],
)
def test_parameterized_generic_typeddict_base_is_refused(typeddict: object) -> None:
    """A TypedDict inheriting ``Base[X]``, directly or further up, is refused."""
    with pytest.raises(SchemaError, match="parameterized generic TypedDict is not"):
        TypedDictSchema(typeddict)  # type: ignore[arg-type]


def test_parameterized_generic_typeddict_base_is_refused_as_a_field() -> None:
    """Nested as a field, the refused TypedDict is named with the field."""
    with pytest.raises(SchemaError, match="field 'child' of '_HoldsBoundChild'"):
        TypedDictSchema(_HoldsBoundChild)


class _LegacyShaped(TypedDict):
    """Carries the metadata an old typing_extensions puts on every TypedDict."""

    name: str


_LegacyShaped.__extra_items__ = None  # type: ignore[attr-defined]
_LegacyShaped.__closed__ = False  # type: ignore[attr-defined]


def test_legacy_extra_items_metadata_reads_as_undeclared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the NoExtraItems sentinel, ``None`` and ``False`` declare nothing."""
    monkeypatch.delattr(typing_extensions, "NoExtraItems")
    # From Python 3.15 typing has PEP 728 (and the sentinel) itself.
    monkeypatch.delattr(typing, "NoExtraItems", raising=False)
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(_LegacyShaped)({"name": "a", "x": None})
    assert isinstance(caught.value.errors[0], ExtraKeysInvalid)
    assert TypedDictSchema(_OpenItems)({"name": "a", "x": 1}) == {"name": "a", "x": 1}


class _DiamondTop(typing_extensions.TypedDict, extra_items=int):
    """The shared base of a diamond, declaring the extra items."""

    name: str


class _DiamondLeft(_DiamondTop):
    """One side of the diamond."""


class _DiamondRight(_DiamondTop):
    """The other side of the diamond."""


class _DiamondJoin(_DiamondLeft, _DiamondRight):
    """Inherits the declaration through both sides."""


class _DiamondUndeclared(TypedDict):
    """The shared base of a diamond that declares nothing."""

    name: str


class _DiamondUndeclaredLeft(_DiamondUndeclared):
    """One side of the undeclared diamond."""


class _DiamondUndeclaredRight(_DiamondUndeclared):
    """The other side of the undeclared diamond."""


class _DiamondUndeclaredJoin(_DiamondUndeclaredLeft, _DiamondUndeclaredRight):
    """Inherits nothing about extra keys, through both sides."""


def test_extra_items_is_found_through_a_diamond() -> None:
    """A declaration reached through two bases applies, and is read once."""
    assert TypedDictSchema(_DiamondJoin)({"name": "a", "x": 1}) == {"name": "a", "x": 1}
    with pytest.raises(MultipleInvalid):
        TypedDictSchema(_DiamondUndeclaredJoin)({"name": "a", "x": 1})


def test_explicitly_open_typeddict_keeps_extra_keys() -> None:
    """``closed=False`` keeps any extra string key as it is."""
    schema = TypedDictSchema(_Loose)
    assert schema({"name": "a", "x": [object]}) == {"name": "a", "x": [object]}
    with pytest.raises(MultipleInvalid):
        schema({"name": "a", 1: "not a string key"})


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (ALLOW_EXTRA, {"name": "a", "x": "one"}),
        (REMOVE_EXTRA, {"name": "a"}),
    ],
)
def test_explicit_extra_wins_over_extra_items(extra: int, expected: object) -> None:
    """An ``extra`` passed to TypedDictSchema replaces the class's declaration."""
    assert (
        TypedDictSchema(_OpenItems, extra=extra)({"name": "a", "x": "one"}) == expected
    )


def test_explicit_prevent_extra_wins_over_extra_items() -> None:
    """``extra=PREVENT_EXTRA`` passed explicitly closes even an extra_items class."""
    with pytest.raises(MultipleInvalid) as caught:
        TypedDictSchema(_OpenItems, extra=PREVENT_EXTRA)({"name": "a", "x": 1})
    assert isinstance(caught.value.errors[0], ExtraKeysInvalid)


def test_explicit_allow_extra_wins_over_closed() -> None:
    """``extra=ALLOW_EXTRA`` passed explicitly opens a ``closed=True`` class."""
    schema = TypedDictSchema(_Closed, extra=ALLOW_EXTRA)
    assert schema({"name": "a", "x": 1}) == {"name": "a", "x": 1}


def test_nested_extra_items_typeddict_keeps_its_declaration() -> None:
    """A PEP 728 TypedDict nested in a dataclass applies its own extra_items."""
    schema = DataclassSchema(_HoldsOpen)
    assert schema({"items": {"name": "a", "x": 1}}).items == {"name": "a", "x": 1}
    with pytest.raises(MultipleInvalid) as caught:
        schema({"items": {"name": "a", "x": "one"}})
    assert caught.value.errors[0].path == ["items", "x"]


def test_enclosing_policy_wins_over_a_nested_declaration() -> None:
    """An ``extra`` passed to the enclosing schema reaches the nested TypedDict too."""
    data = {"items": {"name": "a", "x": "one"}}
    assert DataclassSchema(_HoldsOpen, extra=ALLOW_EXTRA)(data).items == data["items"]


def test_key_extra_wins_over_a_nested_declaration() -> None:
    """A ``Key(extra=...)`` on the field pins the policy over extra_items."""

    @dataclass
    class Holder:
        items: Annotated[_OpenItems, Key(extra=PREVENT_EXTRA)]

    with pytest.raises(MultipleInvalid) as caught:
        DataclassSchema(Holder)({"items": {"name": "a", "x": 1}})
    assert isinstance(caught.value.errors[0], ExtraKeysInvalid)


def test_extra_items_that_cannot_be_validated_is_refused() -> None:
    """An ``extra_items`` the translator refuses names the TypedDict it sits on."""

    class Stream(typing_extensions.TypedDict, extra_items=Iterable[int]):
        name: str

    with pytest.raises(SchemaError, match="extra_items of 'Stream': "):
        TypedDictSchema(Stream)


def test_extra_items_is_described_by_json_schema() -> None:
    """The JSON Schema export renders extra_items as ``additionalProperties``."""
    assert to_json_schema(TypedDictSchema(_OpenItems))["additionalProperties"] == {
        "type": "integer"
    }


class _Login(TypedDict):
    """A TypedDict used as a bare type where a schema is expected."""

    user: str


@pytest.mark.parametrize(
    "build",
    [
        lambda: Schema(_Login),
        lambda: Schema([_Login]),
        lambda: Schema({"login": _Login}),
        lambda: Schema(Any(int, _Login)),
        lambda: Schema(Unordered([_Login])),
    ],
    ids=["root", "list element", "mapping value", "Any branch", "Unordered element"],
)
@pytest.mark.eager_interpreted(
    reason="a lazy schema reports a definition error on first use"
)
def test_a_bare_typeddict_class_is_refused_at_build_time(
    build: Callable[[], Schema],
) -> None:
    """A TypedDict used as a type check is a build error naming TypedDictSchema."""
    with pytest.raises(SchemaError, match=r"use TypedDictSchema\(_Login\)"):
        build()


def test_a_typeddict_schema_validates_where_the_bare_class_is_refused() -> None:
    """Wrapping the TypedDict, as the build error says, validates its fields."""
    schema = Schema(Unordered([TypedDictSchema(_Login), int]))

    assert schema([1, {"user": "a"}]) == [1, {"user": "a"}]
