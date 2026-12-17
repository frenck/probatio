"""Tests for ``__probatio_encode_as__``, the hook a callable describes itself with.

The defining property is a differential grid: for a description ``X`` and a
context ``C``, encoding ``C[f]``, where ``f`` is a plain function described as
``X``, gives exactly what encoding ``C[X]`` gives. That holds for every encoder
and mode, errors included. The tests after the grid pin the rules around it:
precedence, how the hook is read, recursion, and that validation never reads it.
"""

from __future__ import annotations

import contextlib
import enum
import threading
from typing import TYPE_CHECKING, Any

import pytest

import probatio
from probatio import (
    ALLOW_EXTRA,
    REMOVE_EXTRA,
    UNSUPPORTED,
    All,
    Clamp,
    Coerce,
    Email,
    EnsureList,
    Exclusive,
    Forbidden,
    In,
    Inclusive,
    Length,
    Lower,
    Match,
    Maybe,
    Msg,
    NonEmpty,
    Optional,
    Range,
    Remove,
    Required,
    Schema,
    SchemaError,
    Self,
    SomeOf,
    Unique,
    Url,
    to_field_list,
    to_json_schema,
    to_openapi,
)
from probatio.validators import Any as AnyOf

if TYPE_CHECKING:
    from collections.abc import Callable


class _Color(enum.Enum):
    """An enum to describe a callable as."""

    RED = "red"
    GREEN = "green"


def _opaque(value: Any) -> Any:
    """Return the value; a callable no encoder can see into."""
    return value


# The descriptions: one of each kind the encoders render differently.
DESCRIPTIONS: dict[str, Any] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "none-type": type(None),
    "literal-str": "on",
    "literal-int": 5,
    "range": Range(min=1, max=10),
    "range-open-top": Range(min=0),
    "clamp": Clamp(min=0, max=5),
    "length": Length(min=2, max=8),
    "non-empty": NonEmpty(),
    "coerce": Coerce(int),
    "all-coerce-range": All(Coerce(int), Range(min=1)),
    "all-str-length": All(str, Length(max=4)),
    "any": AnyOf(int, str),
    "maybe": Maybe(int),
    "in": In(["a", "b"]),
    "match": Match(r"^a+$"),
    "email": Email(),
    "url": Url(),
    "lower": Lower,
    "mapping": {Required("host"): str, Optional("port", default=80): int},
    "schema-allow-extra": Schema({Required("host"): str}, extra=ALLOW_EXTRA),
    "schema-remove-extra": Schema({"host": str}, extra=REMOVE_EXTRA),
    "list": [int],
    "list-str": [str],
    "list-remove": [Remove(int)],
    "remove": Remove(int),
    "remove-mapping": Remove({"a": int}),
    "ensure-list": EnsureList(int),
    "enum": _Color,
    "unique": Unique(),
    "opaque": _opaque,
    "schema-self": Schema({Optional("children"): [Self]}),
    "mapping-self": {Optional("children"): [Self]},
}


# The contexts: every place a schema node can stand.
CONTEXTS: dict[str, Callable[[Any], Any]] = {
    "top": lambda node: node,
    "schema": Schema,
    "required-value": lambda node: {Required("key"): node},
    "optional-default": lambda node: {Optional("key", default=1): node},
    "list-item": lambda node: [node],
    "all-alone": All,
    "all-first": lambda node: All(node, Range(max=100)),
    "all-first-length": lambda node: All(node, Length(min=1)),
    "all-middle": lambda node: All(str, node, Length(max=9)),
    "all-last": lambda node: All(Range(min=0), node),
    "all-after-range": lambda node: All(Range(min=10), node),
    "all-after-type": lambda node: All(int, node),
    "all-before-unique": lambda node: All(node, Unique()),
    "all-nested": lambda node: All(int, All(node, Range(max=50))),
    "any-branch": lambda node: AnyOf(node, str),
    "any-null": lambda node: AnyOf(None, node),
    "any-null-after": lambda node: AnyOf(node, None),
    "maybe": Maybe,
    "msg": lambda node: Msg(node, "not that"),
    "some-of": lambda node: SomeOf([node, int], min_valid=1),
    "ensure-list-item": EnsureList,
    "ensure-list-item-length": lambda node: All(EnsureList(node), Length(min=1)),
    "list-item-length": lambda node: All([node, str], Length(min=1)),
    "list-item-unique": lambda node: All([node, int], Unique()),
    "list-item-remove-extra": lambda node: Schema(
        All([node], Length(min=1)), extra=REMOVE_EXTRA
    ),
    "nested-mapping": lambda node: {"outer": {Required("inner"): node}},
    "any-key-value": lambda node: {Required(AnyOf("a", "b")): node},
    "allow-extra-value": lambda node: Schema(
        {Required("key"): node}, extra=ALLOW_EXTRA
    ),
    "remove-extra-value": lambda node: Schema(
        {Required("key"): node}, extra=REMOVE_EXTRA
    ),
    "remove-extra-all": lambda node: Schema(
        All(node, {Required("key"): int}), extra=REMOVE_EXTRA
    ),
}


# The descriptions a mapping key can have: what a key may be written as.
KEY_DESCRIPTIONS: dict[str, Any] = {
    "str": str,
    "int": int,
    "object": object,
    "name": "host",
    "number": 5,
    "names": AnyOf("a", "b"),
    "shapes": AnyOf(str, int),
    "match": Match(r"^a"),
    "coerce": Coerce(str),
    "msg-str": Msg(str, "not a name"),
    "required": Required("port"),
    "optional-default": Optional("port", default=1),
    "remove": Remove("x"),
    "remove-shape": Remove(str),
    "required-shape": Required(str),
    "exclusive": Exclusive("port", "group"),
    "inclusive": Inclusive("port", "group"),
    "forbidden": Forbidden("x"),
    "extra": probatio.Extra,
}


# The places a mapping key can stand, under each extra-key policy.
KEY_CONTEXTS: dict[str, Callable[[Any], Any]] = {
    "key-bare": lambda key: {key: int},
    "key-required": lambda key: {Required(key): int},
    "key-optional-default": lambda key: {Optional(key, default=1): int},
    "key-beside-name": lambda key: {"a": str, key: int},
    "key-any-branch": lambda key: {Required(AnyOf(key, "b")): int},
    "key-in-msg-remove": lambda key: Schema(
        All({Msg(key, "bad key"): int}, Length(min=1)), extra=REMOVE_EXTRA
    ),
    "key-beside-shape": lambda key: {key: int, Match(r"^z"): str},
    "key-remove-marker": lambda key: {Remove(key): int, "a": str},
    "key-allow": lambda key: Schema({key: int}, extra=ALLOW_EXTRA),
    "key-remove": lambda key: Schema({key: int}, extra=REMOVE_EXTRA),
    "key-object-value": lambda key: {Required(key): object},
    "key-all-length": lambda key: All({key: int}, Length(min=1)),
    "key-allow-all-length": lambda key: Schema(
        All({key: int}, Length(min=1)), extra=ALLOW_EXTRA
    ),
    "key-remove-all-length": lambda key: Schema(
        All({key: int}, Length(min=1)), extra=REMOVE_EXTRA
    ),
}


def _encode_with(encode: Callable[..., Any], **options: Any) -> Callable[..., Any]:
    """Return an encoder call with these options, taking an optional serializer."""

    def call(schema: Any, custom: Any = None) -> Any:
        if custom is not None:
            return encode(schema, custom_serializer=custom, **options)
        return encode(schema, **options)

    return call


# Every encoder and mode the hook is honored by.
ENCODERS: dict[str, Callable[..., Any]] = {
    "json-schema": _encode_with(to_json_schema),
    "json-schema-strict": _encode_with(to_json_schema, strict=True),
    "openapi-3.0": _encode_with(to_openapi, openapi_version="3.0"),
    "openapi-3.0-strict": _encode_with(to_openapi, openapi_version="3.0", strict=True),
    "openapi-3.1": _encode_with(to_openapi, openapi_version="3.1.0"),
    "openapi-3.1-strict": _encode_with(
        to_openapi, openapi_version="3.1.0", strict=True
    ),
    "field-list": _encode_with(to_field_list),
}


class _DescribedSchema(Schema):
    """A ``Schema`` subclass, to carry a description on a ``Schema`` instance."""


class _CallableDict(dict[str, Any]):
    """A callable ``dict`` subclass, to carry a description on a mapping."""

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value


def _described(description: Any) -> Callable[[Any], Any]:
    """Return a fresh plain function described as ``description``."""

    def described(value: Any) -> Any:
        return value

    described.__probatio_encode_as__ = description  # type: ignore[attr-defined]
    return described


def _described_method(description: Any) -> Any:
    """Return a bound method whose function is described as ``description``."""

    class _Holder:
        def check(self, value: Any) -> Any:
            """Return the value."""
            return value

    _Holder.check.__probatio_encode_as__ = description  # type: ignore[attr-defined]
    return _Holder().check


class _Forwarding:
    """A callable proxy that hands every attribute read on to its target."""

    def __init__(self, target: Any) -> None:
        """Wrap ``target``."""
        object.__setattr__(self, "_target", target)

    def __getattribute__(self, name: str) -> Any:
        """Read ``name`` off the target."""
        return getattr(object.__getattribute__(self, "_target"), name)

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value


def _described_proxy(description: Any) -> Any:
    """Return a forwarding proxy around a function described as ``description``."""
    return _Forwarding(_described(description))


def _described_schema(description: Any) -> Any:
    """Return a ``Schema`` around ``str``, described as ``description``."""
    carrier = _DescribedSchema(str)
    carrier.__probatio_encode_as__ = description  # type: ignore[attr-defined]
    return carrier


def _described_mapping(description: Any) -> Any:
    """Return a callable mapping of its own, described as ``description``."""
    carrier = _CallableDict({"old": str})
    carrier.__probatio_encode_as__ = description  # type: ignore[attr-defined]
    return carrier


# What can carry a description: each must render as its description alone.
CARRIERS: dict[str, Callable[[Any], Any]] = {
    "function": _described,
    "method": _described_method,
    "proxy": _described_proxy,
    "schema": _described_schema,
    "mapping": _described_mapping,
}


# The cells where ``C[f]`` and ``C[X]`` differ by design. A ``Unique`` after a
# plain item type is exempt from strict mode's refusal because nothing changed
# the items. A described step may have changed them (its description says what
# it hands on, not that it kept them), so it never grants the exemption, and
# strict mode refuses where the description written in place passes.
_UNIQUE_EXEMPTIONS = {
    ("list", "all-before-unique"),
    ("list-str", "all-before-unique"),
    ("ensure-list", "all-before-unique"),
}


def _outcome(
    encode: Callable[..., Any], schema: Any, custom: Any = None
) -> tuple[Any, ...]:
    """Encode a schema, and say what came out: the document, or the error."""
    try:
        return ("document", encode(schema, custom))
    except (SchemaError, ValueError) as error:
        return ("error", type(error), str(error))


# What a document is built from; anything else in one is compared by ``repr``.
_DOCUMENT_TYPES = (dict, list, tuple, str, int, float, bool, type(None))


def _strictly_equal(left: Any, right: Any, spelled: tuple[str, str] = ("", "")) -> bool:
    """Compare two documents with their types: ``1``, ``True`` and ``1.0`` differ.

    ``spelled`` is how the described node prints, and how its description does.
    """
    # A field list names a key by the key itself, which may be any object, and
    # one holding the described node (an ``Any`` key) prints the node there.
    if not isinstance(left, _DOCUMENT_TYPES) or not isinstance(right, _DOCUMENT_TYPES):
        node, description = spelled
        return repr(left) == repr(right) or (
            bool(node) and repr(left).replace(node, description) == repr(right)
        )

    if type(left) is not type(right):
        return False

    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _strictly_equal(value, right[key], spelled) for key, value in left.items()
        )

    if isinstance(left, list | tuple):
        return len(left) == len(right) and all(
            _strictly_equal(item, other, spelled)
            for item, other in zip(left, right, strict=True)
        )

    return bool(left == right)


def _same_outcome(
    actual: tuple[Any, ...],
    expected: tuple[Any, ...],
    node: Any,
    description: Any = None,
) -> bool:
    """Whether two outcomes agree, reading a message only up to where it names ``node``.

    An error that prints a container holding the described node prints the
    node, not what it renders as. That is the one way the two can differ.
    """
    if actual[0] != expected[0]:
        return False

    if actual[0] == "document":
        spelled = (
            (repr(node), repr(description)) if description is not None else ("", "")
        )
        return _strictly_equal(actual[1], expected[1], spelled)

    names = [name for name in _names_of(node) if name in actual[2]]
    if not names:
        return actual == expected

    prefix = actual[2][: min(actual[2].index(name) for name in names)]
    return actual[1] is expected[1] and expected[2].startswith(prefix)


def _names_of(node: Any) -> list[str]:
    """Return how an error message may print ``node``.

    Its ``repr``, and for a ``Schema`` what it wraps, which is how a ``Msg``
    around one prints it.
    """
    names = [repr(node)]
    if isinstance(node, Schema):
        names.append(repr(node.schema))
    return names


def _assert_renders_as_written(
    place: Callable[[Any], Any],
    description: Any,
    carrier: Callable[[Any], Any],
    *,
    custom: Any = None,
    unique_exemption: bool = False,
) -> None:
    """Assert every encoder renders the carrier in place as the description in place."""
    for name, encode in ENCODERS.items():
        described = carrier(description)
        expected = _outcome(encode, place(description), custom)
        actual = _outcome(encode, place(described), custom)

        if unique_exemption and name.endswith("-strict"):
            assert actual[0] == "error", name
            assert "Unique" in actual[2], (name, actual)
            continue

        assert _same_outcome(actual, expected, described, description), (
            name,
            actual,
            expected,
        )


@pytest.mark.parametrize("context", CONTEXTS)
@pytest.mark.parametrize("description", DESCRIPTIONS)
def test_described_node_encodes_as_its_description(
    description: str, context: str
) -> None:
    """Every encoder renders C[f] exactly as C[X], for every carrier described as X."""
    for carrier in CARRIERS.values():
        _assert_renders_as_written(
            CONTEXTS[context],
            DESCRIPTIONS[description],
            carrier,
            unique_exemption=(description, context) in _UNIQUE_EXEMPTIONS,
        )


@pytest.mark.parametrize("context", KEY_CONTEXTS)
@pytest.mark.parametrize("description", KEY_DESCRIPTIONS)
def test_described_key_encodes_as_its_description(
    description: str, context: str
) -> None:
    """Every encoder renders a described mapping key as its description in place."""
    _assert_renders_as_written(
        KEY_CONTEXTS[context], KEY_DESCRIPTIONS[description], _described
    )


_CLAIMED = {"x-claimed": True, "valueMin": 1}


class _Unreadable:
    """A validator whose description raises when anything reads it."""

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value

    def __repr__(self) -> str:
        """Print the same as the plain callable it is compared with."""
        return "<node>"

    @property
    def __probatio_encode_as__(self) -> Any:
        message = "the description of a claimed node was read"
        raise AssertionError(message)


class _Plain:
    """A plain callable with no description, claimed the same way."""

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value

    def __repr__(self) -> str:
        """Print the same as the described callable it is compared with."""
        return "<node>"


def _readable(description: Any) -> Callable[[], Any]:
    """Return a factory of callables described as ``description``."""

    def build() -> Any:
        carrier = _Plain()
        carrier.__probatio_encode_as__ = description  # type: ignore[attr-defined]
        return carrier

    return build


# The described nodes a serializer claims: one per description, and one whose
# description raises when read.
CLAIMED_NODES: dict[str, Callable[[], Any]] = {
    "unreadable": _Unreadable,
    **{name: _readable(description) for name, description in DESCRIPTIONS.items()},
}


@pytest.mark.parametrize("context", [*CONTEXTS, *KEY_CONTEXTS])
@pytest.mark.parametrize("node", CLAIMED_NODES)
def test_a_claimed_node_renders_as_any_claimed_callable(
    node: str, context: str
) -> None:
    """Once the serializer claims a node, its description does not matter at all."""
    place = {**CONTEXTS, **KEY_CONTEXTS}[context]
    described = CLAIMED_NODES[node]()
    plain = _Plain()

    for name, encode in ENCODERS.items():
        expected = _outcome(
            encode,
            place(plain),
            lambda seen: _CLAIMED if seen is plain else UNSUPPORTED,
        )
        actual = _outcome(
            encode,
            place(described),
            lambda seen: _CLAIMED if seen is described else UNSUPPORTED,
        )
        assert _same_outcome(actual, expected, described), (name, actual, expected)


@pytest.mark.parametrize("wrap", [Schema, lambda node: Msg(node, "bad")])
@pytest.mark.parametrize("encoder", ENCODERS)
def test_a_claimed_root_wrapper_is_not_looked_inside(
    encoder: str, wrap: Callable[[Any], Any]
) -> None:
    """A described root wrapper the serializer claims renders as the claim, unread inside."""
    wrapper = wrap(_Unreadable())
    wrapper.__probatio_encode_as__ = int  # type: ignore[union-attr]

    claim = {"x-claimed": True}

    result = ENCODERS[encoder](
        wrapper, lambda seen: dict(claim) if seen is wrapper else UNSUPPORTED
    )

    assert result == claim


# Descriptions that wrap the very node they describe. Rendering marks the node
# while its description renders, so the inner one is the opaque callable it is,
# and every look-ahead that follows descriptions must stop there too.
SELF_WRAPPING: dict[str, Callable[[Any], Any]] = {
    "msg": lambda node: Msg(node, "bad"),
    "list": lambda node: [node],
    "remove-list": lambda node: Remove([node]),
    "all": All,
    "maybe": Maybe,
    "schema": Schema,
    "any": lambda node: AnyOf(node, "b"),
    "required": Required,
}


def _within_seconds(work: Callable[[], Any], seconds: float = 10) -> Any:
    """Run ``work``, and fail rather than hang when it does not finish in time."""
    result: list[Any] = []
    worker = threading.Thread(target=lambda: result.append(work()), daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), "the encoder did not terminate"
    return result[0]


@pytest.mark.parametrize("context", [*CONTEXTS, *KEY_CONTEXTS])
@pytest.mark.parametrize("shape", SELF_WRAPPING)
def test_a_description_wrapping_its_own_node_renders_as_written(
    shape: str, context: str
) -> None:
    """A node described as a wrapper around itself renders as that wrapper around an opaque node."""
    place = {**CONTEXTS, **KEY_CONTEXTS}[context]
    wrap = SELF_WRAPPING[shape]
    described = _Plain()
    described.__probatio_encode_as__ = wrap(described)  # type: ignore[attr-defined]
    plain = _Plain()

    for name, encode in ENCODERS.items():
        actual = _within_seconds(lambda: _outcome(encode, place(described)))  # noqa: B023
        if shape in {"schema", "list", "remove-list"} and context in KEY_CONTEXTS:
            # A ``Schema`` and a list are unhashable, so they cannot be written
            # as a key to compare with: terminating is the property here.
            continue

        written = wrap(plain)
        expected = _outcome(encode, place(written))
        assert _same_outcome(actual, expected, described, written), (
            name,
            actual,
            expected,
        )


# The validators the encoders look ahead at, each claimed with a field of its own
# that a look-ahead could wrongly read, merge or replace.
_LOOKED_AHEAD_AT = (Clamp, EnsureList, Unique, Range, Length, Msg)


def _claims_the_builtins(node: Any) -> Any:
    """Claim ``int``, ``str`` and the looked-ahead-at validators; defer on the rest."""
    if node is int:
        return {"x-int": True}
    if node is str:
        return {"x-str": True, "valueMin": 2}
    if type(node) in _LOOKED_AHEAD_AT:
        return {f"x-{type(node).__name__}": True, "valueMin": 3}
    return UNSUPPORTED


@pytest.mark.parametrize("context", CONTEXTS)
@pytest.mark.parametrize("description", DESCRIPTIONS)
def test_a_claim_inside_the_description_renders_as_written(
    description: str, context: str
) -> None:
    """A serializer claiming a node inside the description sees it as written in place."""
    _assert_renders_as_written(
        CONTEXTS[context],
        DESCRIPTIONS[description],
        _described,
        # The serializer claims the ``Unique``, so no strict refusal is left
        # to tell the two apart: the exemption cells render as written too.
        custom=_claims_the_builtins,
    )


@pytest.mark.parametrize("context", KEY_CONTEXTS)
@pytest.mark.parametrize("description", KEY_DESCRIPTIONS)
def test_a_claim_inside_a_key_description_renders_as_written(
    description: str, context: str
) -> None:
    """A serializer claiming part of a key's description sees it as written in place."""
    _assert_renders_as_written(
        KEY_CONTEXTS[context],
        KEY_DESCRIPTIONS[description],
        _described,
        custom=_claims_the_builtins,
    )


@pytest.mark.parametrize("encode", ENCODERS.values(), ids=ENCODERS)
def test_described_as_a_described_callable_follows_the_chain(
    encode: Callable[[Any], Any],
) -> None:
    """A description that is itself described renders as the end of the chain."""
    schema = {Required("key"): All(Coerce(int), Range(min=1))}
    chained = {Required("key"): _described(_described(schema[Required("key")]))}

    assert _outcome(encode, chained) == _outcome(encode, schema)


def test_custom_serializer_wins_over_the_description() -> None:
    """A custom serializer's answer for the node itself beats its description."""
    port = _described(All(int, Range(min=1, max=65535)))

    def custom(node: Any) -> Any:
        return {"type": "string"} if node is port else UNSUPPORTED

    assert to_json_schema(port, custom_serializer=custom) == {"type": "string"}
    assert to_openapi(port, custom_serializer=custom) == {"type": "string"}
    assert to_field_list({"port": port}, custom_serializer=custom) == [
        {"type": "string", "name": "port", "required": False}
    ]


def test_custom_serializer_wins_inside_an_all() -> None:
    """A custom serializer's answer for a described All part beats its description."""
    port = _described(Range(min=1, max=65535))

    def custom(node: Any) -> Any:
        return {"type": "string"} if node is port else UNSUPPORTED

    rendered = to_json_schema(All(port, Length(max=5)), custom_serializer=custom)

    assert rendered == {"type": "string", "maxLength": 5}
    assert to_openapi(All(port, Length(max=5)), custom_serializer=custom) == rendered


def test_custom_serializer_deferring_falls_through_to_the_description() -> None:
    """A custom serializer that returns UNSUPPORTED leaves the description to render."""
    port = _described(All(int, Range(min=1, max=65535)))
    seen: list[Any] = []

    def custom(node: Any) -> Any:
        seen.append(node)
        return UNSUPPORTED

    expected = {"type": "integer", "minimum": 1, "maximum": 65535}
    assert to_json_schema(port, custom_serializer=custom) == expected
    assert seen[0] is port


def test_custom_serializer_is_offered_the_nodes_inside_the_description() -> None:
    """The custom serializer still sees, and may claim, what the description holds."""
    inner = _described(int)
    outer = _described({Required("count"): inner})
    seen: list[Any] = []

    def custom(node: Any) -> Any:
        seen.append(node)
        return {"type": "number"} if node is int else UNSUPPORTED

    rendered = to_json_schema(outer, custom_serializer=custom)

    assert rendered["properties"]["count"] == {"type": "number"}
    assert outer in seen
    assert inner in seen
    assert int in seen


def test_custom_serializer_claims_a_described_ensure_list_head() -> None:
    """A custom serializer's answer for a described leading EnsureList stands."""
    plain = EnsureList(int)
    head = _described(plain)

    def custom(node: Any) -> Any:
        return {"type": "array"} if node in (head, plain) else UNSUPPORTED

    for encode in (to_json_schema, to_openapi):
        described = encode(All(head, Length(min=1)), custom_serializer=custom)
        written = encode(All(plain, Length(min=1)), custom_serializer=custom)
        assert described == written
        assert described["type"] == "array"


def test_custom_serializer_claims_a_described_part_with_its_own_call() -> None:
    """A custom serializer's answer for a part described as an override keeps the rest."""

    class Doubled(Range):
        """A Range subclass with its own ``__call__``."""

        def __call__(self, value: Any) -> Any:
            return super().__call__(value) * 2

    part = _described(Doubled(min=1))

    def custom(node: Any) -> Any:
        return {"type": "integer"} if node is part else UNSUPPORTED

    rendered = to_json_schema(All(part, Range(max=9)), custom_serializer=custom)

    assert rendered == {"type": "integer", "maximum": 9}
    assert to_json_schema(All(part, Range(max=9))) == {}


def test_custom_serializer_claims_a_described_all_member_in_a_field_list() -> None:
    """In a field list, a custom answer for a member described as an All stands."""
    part = _described(All(int, Range(min=1)))

    def custom(node: Any) -> Any:
        return {"type": "string"} if node is part else UNSUPPORTED

    assert to_field_list(
        {"key": All(part, Length(max=3))}, custom_serializer=custom
    ) == [{"type": "string", "lengthMax": 3, "name": "key", "required": False}]


def test_custom_serializer_claims_a_described_mapping_in_a_field_list() -> None:
    """A custom answer for a node described as a mapping is the whole field list."""
    form = _described({Required("host"): str})
    deeper = _described(form)

    def custom(node: Any) -> Any:
        return {"type": "form"} if node is form else UNSUPPORTED

    assert to_field_list(form, custom_serializer=custom) == {"type": "form"}
    assert to_field_list(deeper, custom_serializer=custom) == {"type": "form"}


def test_custom_serializer_claims_a_node_described_as_a_schema() -> None:
    """A custom answer for a node described as a ``Schema`` is the whole field list."""
    form = _described(Schema({Required("host"): str}, required=True))

    def custom(node: Any) -> Any:
        return {"type": "form"} if node is form else UNSUPPORTED

    assert to_field_list(form, custom_serializer=custom) == {"type": "form"}
    assert to_field_list(form) == [{"type": "string", "name": "host", "required": True}]


def test_a_cycle_through_a_part_with_its_own_call_terminates() -> None:
    """A part with its own ``__call__`` in a description cycle widens, and stops there."""

    class Doubled(Range):
        """A Range subclass with its own ``__call__``."""

        def __call__(self, value: Any) -> Any:
            return super().__call__(value) * 2

    part = Doubled(min=1)
    looping = _described(part)
    part.__probatio_encode_as__ = looping  # type: ignore[attr-defined]
    offered: list[Any] = []

    def custom(node: Any) -> Any:
        offered.append(node)
        return UNSUPPORTED

    assert to_json_schema(All(part, Range(max=9)), custom_serializer=custom) == {}
    assert part in offered
    assert looping in offered


def test_custom_serializer_sees_a_described_node_once_per_call() -> None:
    """Looking ahead at a described node and rendering it ask the serializer once."""
    part = _described(EnsureList(int))
    seen: list[Any] = []

    def custom(node: Any) -> Any:
        seen.append(node)
        return UNSUPPORTED

    for encode in (to_json_schema, to_openapi):
        seen.clear()
        encode(All(part, Length(min=1)), custom_serializer=custom)
        assert sum(node is part for node in seen) == 1


class _Proxy:
    """A validator with a ``__getattr__``, which may carry a description, but has none."""

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)

    def __call__(self, value: Any) -> Any:
        return value


@pytest.mark.parametrize("encode", ENCODERS.values(), ids=ENCODERS)
@pytest.mark.parametrize("node", [_Proxy(), _described(int)], ids=["proxy", "hook"])
def test_each_rendering_of_a_claimed_node_gets_its_own_answer(
    encode: Callable[..., Any], node: Any
) -> None:
    """One key's annotations never leak into another rendering of the same node."""

    def custom(candidate: Any) -> Any:
        return {"type": "string"} if candidate is node else UNSUPPORTED

    schema = {Optional("a", description="A", default="x"): node, "b": node}
    rendered = encode(schema, custom)
    if isinstance(rendered, list):
        assert rendered[1] == {"type": "string", "name": "b", "required": False}
    else:
        assert rendered["properties"]["b"] == {"type": "string"}


def test_custom_serializer_claims_a_wildcard_value() -> None:
    """A claimed ``object`` value under a required ``Any`` key keeps the claim."""
    described = _described(object)

    def custom(node: Any) -> Any:
        return {"type": "string"} if node in (object, described) else UNSUPPORTED

    for value in (object, described):
        rendered = to_openapi(
            {Required(AnyOf("a", "b")): value}, custom_serializer=custom
        )
        assert rendered["properties"] == {
            "a": {"type": "string"},
            "b": {"type": "string"},
        }


class _UnreadableSchema(Schema):
    """A ``Schema`` whose description raises when anything reads it."""

    @property
    def __probatio_encode_as__(self) -> Any:
        message = "the description of a claimed Schema was read"
        raise AssertionError(message)


def test_custom_serializer_claims_a_described_schema() -> None:
    """A claimed ``Schema`` carrying a description renders the claim, unread."""
    wrapper = _UnreadableSchema(str)

    def custom(node: Any) -> Any:
        return {"type": "integer"} if node is wrapper else UNSUPPORTED

    assert to_json_schema(wrapper, custom_serializer=custom) == {"type": "integer"}
    assert to_openapi(wrapper, custom_serializer=custom) == {"type": "integer"}
    assert to_json_schema({"key": wrapper}, custom_serializer=custom)["properties"] == {
        "key": {"type": "integer"}
    }
    assert to_field_list(wrapper, custom_serializer=custom) == {"type": "integer"}


def test_a_node_hiding_its_dict_has_no_description() -> None:
    """A node whose ``__dict__`` cannot be read carries no description."""

    class Hidden:
        """A callable that hides its instance dictionary."""

        def __call__(self, value: Any) -> Any:
            return value

        @property
        def __dict__(self) -> Any:  # type: ignore[override]
            message = "no dictionary here"
            raise AttributeError(message)

    assert to_json_schema({"key": Hidden()})["properties"]["key"] == {}


def test_a_class_level_property_is_read_once_per_call() -> None:
    """An instance describing itself through a property is asked once per call."""
    reads: list[int] = []

    class Selector:
        """A validator instance that builds its description from its config."""

        def __init__(self, low: int, high: int) -> None:
            self.low = low
            self.high = high

        def __call__(self, value: Any) -> Any:
            return value

        @property
        def __probatio_encode_as__(self) -> Any:
            reads.append(1)
            return All(int, Range(min=self.low, max=self.high))

    selector = Selector(1, 5)
    schema = {"first": selector, "second": selector, "third": All(selector, int)}

    rendered = to_json_schema(schema)

    expected = {"type": "integer", "minimum": 1, "maximum": 5}
    assert rendered["properties"]["first"] == expected
    assert rendered["properties"]["third"] == expected
    assert len(reads) == 1

    to_openapi(schema)
    to_field_list(schema)
    assert len(reads) == 3


def test_a_class_used_as_a_schema_reads_its_class_attribute() -> None:
    """A class used as a schema renders the description it sets for itself."""

    class Temperature:
        """A type that describes itself as a bounded number."""

        __probatio_encode_as__ = All(float, Range(min=-50, max=60))

    class Inherited(Temperature):
        """A subclass that inherits the description."""

    expected = {"type": "number", "minimum": -50, "maximum": 60}
    assert to_json_schema(Temperature) == expected
    assert to_json_schema(Inherited) == expected
    assert to_openapi(Temperature) == expected


def test_a_class_ignores_a_property_meant_for_its_instances() -> None:
    """A class used as a schema ignores a description its instances get by property."""

    class Selector:
        """A type whose instances describe themselves."""

        @property
        def __probatio_encode_as__(self) -> Any:
            return int

    assert to_json_schema({"key": Selector()})["properties"]["key"] == {
        "type": "integer"
    }
    with pytest.raises(SchemaError, match="the type 'Selector'"):
        to_json_schema(Selector, strict=True)


def test_a_class_ignores_a_description_from_its_metaclass() -> None:
    """A class used as a schema does not take a description its metaclass sets."""

    class Meta(type):
        """A metaclass that describes the classes it makes."""

        __probatio_encode_as__ = int

    class Plain(metaclass=Meta):
        """A class whose metaclass carries the hook."""

    with pytest.raises(SchemaError, match="the type 'Plain'"):
        to_json_schema(Plain, strict=True)


def test_a_none_description_means_no_description() -> None:
    """A hook set to None leaves the node as if it had none."""
    described = _described(None)
    described.__probatio_encode_as__ = None  # type: ignore[attr-defined]

    assert to_json_schema(described) == {}
    with pytest.raises(SchemaError, match="cannot represent the validator"):
        to_json_schema(described, strict=True)
    with pytest.raises(ValueError, match="unable to serialize schema"):
        to_field_list({"key": described})


def test_a_subclass_with_its_own_call_renders_its_description() -> None:
    """A built-in subclass with its own ``__call__`` and a description renders it."""

    class Port(Range):
        """A Range that also accepts a string, and says what it hands on."""

        __probatio_encode_as__ = All(int, Range(min=1, max=65535))

        def __call__(self, value: Any) -> Any:
            return super().__call__(int(value))

    expected = {"type": "integer", "minimum": 1, "maximum": 65535}
    assert to_json_schema(Port(min=1, max=65535), strict=True) == expected
    assert to_openapi(Port(min=1, max=65535), strict=True) == expected
    assert to_json_schema(All(Port(min=1), Range(max=80)), strict=True) == (
        to_json_schema(All(Port.__probatio_encode_as__, Range(max=80)))
    )
    assert to_field_list({"port": Port(min=1)}) == [
        {
            "type": "integer",
            "valueMin": 1,
            "valueMax": 65535,
            "name": "port",
            "required": False,
        }
    ]


def test_a_schema_subclass_with_a_description_renders_it() -> None:
    """A ``Schema`` that describes itself renders its description, not its contents."""

    class Described(Schema):
        """A Schema carrying a description."""

        __probatio_encode_as__ = int

    assert to_json_schema(Described(str)) == {"type": "integer"}
    assert to_openapi(Described(str)) == {"type": "integer"}


def _self_referencing() -> Callable[[Any], Any]:
    """Return a function described as an All holding itself."""
    described = _described(None)
    described.__probatio_encode_as__ = All(described, int)  # type: ignore[attr-defined]
    return described


def _cycle() -> tuple[Callable[[Any], Any], Callable[[Any], Any]]:
    """Return two functions each described in terms of the other."""
    first = _described(None)
    second = _described(None)
    first.__probatio_encode_as__ = All(second, int)  # type: ignore[attr-defined]
    second.__probatio_encode_as__ = Maybe(first)  # type: ignore[attr-defined]
    return first, second


@pytest.mark.parametrize(
    "build",
    [
        _self_referencing,
        lambda: _cycle()[0],
        lambda: All(_self_referencing(), Range(max=5)),
        lambda: All(_cycle()[0], Range(max=5)),
        lambda: Schema(All(_cycle()[1], {"key": int}), extra=REMOVE_EXTRA),
        lambda: All(_described(EnsureList(_self_referencing())), Length(min=1)),
    ],
    ids=["self", "cycle", "self-in-all", "cycle-in-all", "cycle-drops", "ensure-list"],
)
def test_a_description_holding_its_own_node_terminates(
    build: Callable[[], Any],
) -> None:
    """A description that reaches its own node renders it opaque instead of looping."""
    for openapi_version in ("3.0", "3.1.0"):
        to_openapi(build(), openapi_version=openapi_version)
    to_json_schema(build())

    with pytest.raises(SchemaError, match="cannot represent"):
        to_json_schema(build(), strict=True)
    with pytest.raises(SchemaError, match="cannot represent"):
        to_openapi(build(), strict=True)


def test_a_self_referencing_description_renders_the_inner_node_open() -> None:
    """The node inside its own description renders as the opaque callable it is."""
    described = _self_referencing()

    assert to_json_schema(described) == {"type": "integer"}
    assert to_json_schema({"key": described})["properties"]["key"] == {
        "type": "integer"
    }


def test_a_leading_ensure_list_keeps_its_description_in_force() -> None:
    """A head described as an EnsureList of itself renders its item opaque."""
    head = _described(None)
    head.__probatio_encode_as__ = EnsureList(head)  # type: ignore[attr-defined]

    rendered = to_json_schema(All(head, Length(min=1)))

    assert rendered["anyOf"][-1] == {"type": "array", "items": {}, "minItems": 1}
    for openapi_version in ("3.0", "3.1.0"):
        rendered = to_openapi(All(head, Length(min=1)), openapi_version=openapi_version)
        assert rendered["anyOf"][-1]["items"] == {}


def test_a_leading_ensure_list_in_a_description_cycle_terminates() -> None:
    """A leading EnsureList that is part of a description cycle renders and stops."""
    head = EnsureList(int)
    back = _described(head)
    head.__probatio_encode_as__ = back  # type: ignore[attr-defined]

    assert to_json_schema(All(head, Length(min=1))) == to_json_schema(
        All(EnsureList(int), Length(min=1))
    )


def test_a_schema_at_its_own_cycle_edge_renders_as_undescribed() -> None:
    """A described ``Schema`` inside its own description renders as it would undescribed."""
    wrapper = _DescribedSchema(str)
    wrapper.__probatio_encode_as__ = {"child": wrapper}  # type: ignore[attr-defined]

    assert to_json_schema(wrapper) == to_json_schema({"child": Schema(str)})
    assert to_openapi(wrapper) == to_openapi({"child": Schema(str)})


@pytest.mark.parametrize("encoder", [name for name in ENCODERS if name != "field-list"])
def test_a_root_schema_back_from_a_description_cycle_keeps_its_self(
    encoder: str,
) -> None:
    """A root ``Schema`` a description cycle comes back to still owns its ``Self``."""
    recursive = Schema({"child": Self})
    plain = Schema({"child": Self})
    alias = _Plain()
    alias.__probatio_encode_as__ = recursive  # type: ignore[attr-defined]
    recursive.__probatio_encode_as__ = alias  # type: ignore[attr-defined]

    assert ENCODERS[encoder](recursive) == ENCODERS[encoder](plain)


def test_a_cycle_in_a_field_list_terminates() -> None:
    """A cycle of described callables in a field list ends in the usual error."""
    first, _second = _cycle()

    with pytest.raises(ValueError, match="unable to serialize schema"):
        to_field_list({"key": first})

    looping = _described(None)
    looping.__probatio_encode_as__ = All(looping, int)  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="unable to serialize schema"):
        to_field_list({"key": looping})

    form = _described(None)
    form.__probatio_encode_as__ = _described(form)  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="unable to serialize schema"):
        to_field_list(form)


def test_validation_calls_the_callable_and_never_reads_the_hook() -> None:
    """Validating a described callable runs it, and never touches the hook."""
    calls: list[Any] = []

    class Strict:
        """A validator whose description raises if anything reads it."""

        def __call__(self, value: Any) -> Any:
            calls.append(value)
            return value * 2

        @property
        def __probatio_encode_as__(self) -> Any:
            message = "validation read the encoder hook"
            raise AssertionError(message)

    validator = Strict()
    schema = Schema({Required("key"): All(validator, int), "other": [validator]})

    assert schema({"key": 2, "other": [3]}) == {"key": 4, "other": [6]}
    assert calls == [2, 3]
    assert probatio.Schema(validator)(5) == 10


def test_the_hook_is_read_outside_an_encoder_call() -> None:
    """The shared reader works without an encoder call around it."""
    from probatio.codecs._describe import describing, description_of  # noqa: PLC0415

    described = _described(int)

    assert description_of(described) is int
    with describing(described):
        assert description_of(described) is None
    assert description_of(described) is int


def test_a_probatio_instance_is_read_after_its_class_was_seen() -> None:
    """Knowing a Probatio class carries no hook still reads each instance's own."""
    to_json_schema(Range(min=1))
    described = Range(min=1)
    described.__probatio_encode_as__ = str  # type: ignore[attr-defined]

    assert to_json_schema(described) == {"type": "string"}
    assert to_json_schema(Range(min=1)) == {"type": "number", "minimum": 1}


def test_a_subclass_of_a_probatio_class_is_judged_on_its_own() -> None:
    """A subclass setting the hook in its namespace is read after its base was seen."""
    to_json_schema(Range(min=1))

    class Port(Range):
        """A ``Range`` describing itself through its class."""

        __probatio_encode_as__ = str

    assert to_json_schema(Port(min=1)) == {"type": "string"}
    assert to_json_schema(Port) == {"type": "string"}


def test_a_class_outside_probatio_is_read_again_on_every_call() -> None:
    """A hook set on a user's class after it was first encoded is seen."""

    class Port(Range):
        """A ``Range`` that learns its description later."""

    port = Port(min=1)
    assert to_json_schema(port) == {"type": "number", "minimum": 1}
    before = to_json_schema(Port)

    Port.__probatio_encode_as__ = str  # type: ignore[attr-defined]
    assert to_json_schema(port) == {"type": "string"}
    assert to_json_schema(Port) == {"type": "string"} != before


def _passthrough(value: Any) -> Any:
    """Hand the value back, a callable for a custom serializer to claim."""
    return value


# Where an encoder writes beside, or into, what a custom serializer answers: a
# ``nullable``, a key's ``default`` and ``description``, an ``Any`` branch it
# merges, a field's ``name`` and ``required``.
_ANNOTATED_CONTEXTS: dict[str, Any] = {
    "Maybe": {"key": Maybe(_passthrough)},
    "Optional with a default": {
        Optional("key", default="x", description="what it is"): _passthrough
    },
    "Any with None": {"key": AnyOf(_passthrough, None)},
    "Any with a nullable twin": {"key": AnyOf(_passthrough, Maybe(_passthrough))},
    "Any with a nullable neighbor": {"key": AnyOf(_passthrough, Maybe(int))},
    "field list": {Required("key", description="what it is"): _passthrough},
}


# A tuple dumps as a JSON array, so a serializer may answer with one.
_SHARED_ANSWERS: dict[str, Callable[[], dict[str, Any]]] = {
    "list": lambda: {"type": "string", "enum": ["a"], "anyOf": [{"minLength": 1}]},
    "tuple": lambda: {"type": "string", "enum": ("a",), "anyOf": ({"minLength": 1},)},
    # A bare union is flattened into its neighbors, so its branches are exposed.
    "list branches": lambda: {"anyOf": [{"type": "integer"}]},
    "tuple branches": lambda: {"anyOf": ({"type": "integer"},)},
}


@pytest.mark.parametrize("answer", _SHARED_ANSWERS.values(), ids=list(_SHARED_ANSWERS))
@pytest.mark.parametrize(
    "context", _ANNOTATED_CONTEXTS.values(), ids=list(_ANNOTATED_CONTEXTS)
)
@pytest.mark.parametrize("encode", ENCODERS.values(), ids=list(ENCODERS))
def test_a_serializer_answer_is_never_written_into(
    encode: Callable[..., Any],
    context: Any,
    answer: Callable[[], dict[str, Any]],
) -> None:
    """The dict a custom serializer hands out is the same after every encoder and mode."""
    shared = answer()
    pristine = answer()

    def serializer(node: Any) -> Any:
        return shared if node is _passthrough else UNSUPPORTED

    with contextlib.suppress(SchemaError, ValueError):
        encode(context, serializer)

    assert shared == pristine


class _UnhashableMeta(type):
    """A metaclass whose classes cannot be hashed."""

    __hash__ = None  # type: ignore[assignment]


class _HiddenMroMeta(type):
    """A metaclass that hides its classes' MRO behind a raising property."""

    @property
    def __mro__(cls) -> tuple[type, ...]:  # type: ignore[override]
        """Refuse to tell."""
        message = "__mro__"
        raise AttributeError(message)


class _UnhashableCallable(metaclass=_UnhashableMeta):
    """A callable whose class cannot be a dictionary key."""

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value


class _HiddenMroCallable(metaclass=_HiddenMroMeta):
    """A callable whose class hides its MRO."""

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value


class _PlainCallable:
    """A callable with an ordinary class, the one the others must render like."""

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value


class _RefusedHash:
    """A ``__hash__`` descriptor that answers on an instance and refuses the class."""

    def __get__(self, instance: Any, owner: type) -> Any:
        """Hand an instance a hash, and raise when read off the class."""
        if instance is None:
            message = "read the hash off an instance"
            raise AttributeError(message)
        return lambda: 1


class _RefusedHashCallable:
    """A callable whose ``__hash__`` descriptor refuses a read on the class."""

    __hash__ = _RefusedHash()  # type: ignore[assignment]

    def __call__(self, value: Any) -> Any:
        """Return the value."""
        return value


_ODD_METACLASS_NODES = {
    "hash refused on the class": _RefusedHashCallable(),
    "unhashable class": _UnhashableCallable,
    "unhashable instance": _UnhashableCallable(),
    "hidden MRO class": _HiddenMroCallable,
    "hidden MRO instance": _HiddenMroCallable(),
}


def _encoded_or_refused(encode: Callable[..., Any], schema: Any) -> Any:
    """Encode ``schema``, or name the exception that refused it."""
    try:
        return encode(schema)
    except (SchemaError, ValueError) as error:
        return type(error)


@pytest.mark.parametrize(
    "node", _ODD_METACLASS_NODES.values(), ids=list(_ODD_METACLASS_NODES)
)
@pytest.mark.parametrize("encode", ENCODERS.values(), ids=list(ENCODERS))
def test_a_callable_with_an_odd_metaclass_renders_like_any_other(
    encode: Callable[..., Any], node: Any
) -> None:
    """An unhashable or MRO-hiding metaclass renders, widens and refuses as usual."""
    plain = _PlainCallable if isinstance(node, type) else _PlainCallable()

    for wrap in (lambda inner: {"key": inner}, Maybe, lambda inner: All(inner, int)):
        assert _encoded_or_refused(encode, wrap(node)) == _encoded_or_refused(
            encode, wrap(plain)
        )


@pytest.mark.parametrize(
    "node", _ODD_METACLASS_NODES.values(), ids=list(_ODD_METACLASS_NODES)
)
@pytest.mark.parametrize("encode", ENCODERS.values(), ids=list(ENCODERS))
def test_a_serializer_claims_a_callable_with_an_odd_metaclass(
    encode: Callable[..., Any], node: Any
) -> None:
    """A custom serializer still gets the first say on such a callable."""

    def serializer(seen: Any) -> Any:
        return {"type": "string"} if seen is node else UNSUPPORTED

    assert "string" in str(encode({"key": node}, serializer))
