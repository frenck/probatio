"""Differential conformance tests: probatio must behave like voluptuous.

Each case builds the same schema in both libraries (the API is identical, that is
the whole point), runs the same input through both, and asserts they agree: the
same accepted/normalized result, or rejection with the same error paths. Error
message wording is intentionally not compared, probatio is free to improve it.

voluptuous is a dev-only oracle here; no code is copied from it.
"""

from __future__ import annotations

import copy
import itertools
from typing import Any

import pytest
import voluptuous

import probatio


def basic_mapping(lib: Any) -> Any:
    """Required + Optional-with-default + a typed value."""
    return lib.Schema(
        {
            lib.Required("name"): str,
            lib.Optional("port", default=8080): int,
        },
    )


def all_coerce_range(lib: Any) -> Any:
    """A chained All(Coerce, Range) value."""
    return lib.Schema(
        {lib.Required("n"): lib.All(lib.Coerce(int), lib.Range(min=0, max=10))}
    )


def any_value(lib: Any) -> Any:
    """An Any of two types."""
    return lib.Schema({"v": lib.Any(int, str)})


def list_of_ints(lib: Any) -> Any:
    """A list whose items must all be ints."""
    return lib.Schema({"items": [int]})


def membership(lib: Any) -> Any:
    """An In membership check."""
    return lib.Schema({"color": lib.In(["red", "green"])})


def nested_mapping(lib: Any) -> Any:
    """A mapping nested inside a mapping."""
    return lib.Schema({"a": {"b": int}})


def remove_key(lib: Any) -> Any:
    """A Remove key that still validates its value before dropping it."""
    return lib.Schema({lib.Required("id"): int, lib.Remove("note"): str})


def extra_key(lib: Any) -> Any:
    """An Extra catch-all that validates every otherwise-unmatched key."""
    return lib.Schema({lib.Required("id"): int, lib.Extra: str})


def type_key(lib: Any) -> Any:
    """A mapping keyed by a type, so unmatched keys fail the key validator."""
    return lib.Schema({str: int})


def mixed_key(lib: Any) -> Any:
    """A mapping mixing a literal key with a type key."""
    return lib.Schema({"a": int, int: str})


def two_type_keys(lib: Any) -> Any:
    """Two type keys, so a key failing both reports the first key validator."""
    # Both must stay bare ``isinstance`` keys: ``float`` honors the numeric tower
    # (ADR-017), which would coerce an int key instead of inlining the check.
    return lib.Schema({int: str, bytes: str})


def callable_key(lib: Any) -> Any:
    """A callable (non-type) key: the key must coerce to an int."""
    return lib.Schema({lib.Coerce(int): str})


def callable_key_nested(lib: Any) -> Any:
    """A callable key over a nested mapping, so a value error comes from deeper."""
    return lib.Schema({lib.Coerce(int): {"a": int}})


def two_callable_keys(lib: Any) -> Any:
    """Two callable keys, so a key failing both keeps the first key error."""
    return lib.Schema({lib.Coerce(int): str, lib.Coerce(float): bool})


def remove_extra_mapping(lib: Any) -> Any:
    """A literal-keyed mapping that drops unmatched keys."""
    return lib.Schema({"a": int}, extra=lib.REMOVE_EXTRA)


def literal_value(lib: Any) -> Any:
    """A Literal match."""
    return lib.Schema(lib.Literal("on"))


def set_from_list(lib: Any) -> Any:
    """A Set conversion."""
    return lib.Schema(lib.Set())


def unordered_pair(lib: Any) -> Any:
    """An Unordered pair of element validators."""
    return lib.Schema(lib.Unordered([str, int]))


def nested_schema_subclass(lib: Any) -> Any:
    """A Schema subclass that post-processes in __call__, nested as a value."""

    class Defaulting(lib.Schema):  # type: ignore[misc, name-defined]
        """Fill in a missing key once the wrapped schema has validated."""

        def __call__(self, data: Any) -> Any:
            """Validate, then default the icon key."""
            result = super().__call__(data)
            result.setdefault("icon", None)
            return result

    return lib.Schema({lib.Required("device"): Defaulting({lib.Required("name"): str})})


def extend_with_remove(lib: Any) -> Any:
    """A Remove marker merged in over an existing Required key."""
    base = lib.Schema({lib.Required("a"): int, lib.Required("b"): int})
    return base.extend({lib.Remove("b"): int}, extra=lib.ALLOW_EXTRA)


def extend_over_remove(lib: Any) -> Any:
    """A Required marker merged in over an existing Remove key."""
    base = lib.Schema(
        {lib.Required("a"): int, lib.Remove("b"): int}, extra=lib.ALLOW_EXTRA
    )
    return base.extend({lib.Required("b"): int})


def some_of(lib: Any) -> Any:
    """A SomeOf with a minimum pass count."""
    return lib.Schema(lib.SomeOf(min_valid=2, validators=[lib.Range(1, 5), int, 3]))


# The default builders below change a marker's ``default`` after the schema is
# built and validated a few times (enough to compile it in the ``--lazy-auto``
# lane), so the case checks the default is read at validation time in both.
_WARM_UP_CALLS = 3


def _warm(schema: Any, data: Any) -> Any:
    """Validate ``data`` a few times, then hand the schema back."""
    for _ in range(_WARM_UP_CALLS):
        schema(dict(data))
    return schema


def reassigned_optional_default(lib: Any) -> Any:
    """An Optional default replaced after the build."""
    marker = lib.Optional("b", default=1)
    schema = _warm(lib.Schema({marker: int}), {})
    marker.default = lambda: 5
    return schema


def removed_optional_default(lib: Any) -> Any:
    """An Optional default set to UNDEFINED after the build."""
    marker = lib.Optional("b", default=1)
    schema = _warm(lib.Schema({marker: int}), {})
    marker.default = lib.UNDEFINED
    return schema


def removed_required_default(lib: Any) -> Any:
    """A Required default set to UNDEFINED after the build: a missing key fails."""
    marker = lib.Required("b", default=1)
    schema = _warm(lib.Schema({marker: int}), {})
    marker.default = lib.UNDEFINED
    return schema


def gained_required_default(lib: Any) -> Any:
    """A Required marker given a default after the build."""
    marker = lib.Required("b")
    schema = _warm(lib.Schema({marker: int}), {"b": 1})
    marker.default = lib.default_factory(5)
    return schema


def reassigned_inclusive_default(lib: Any) -> Any:
    """An Inclusive default replaced after the build."""
    marker = lib.Inclusive("b", "group", default=1)
    schema = _warm(lib.Schema({marker: int, lib.Inclusive("c", "group"): int}), {})
    marker.default = lambda: 5
    return schema


def reassigned_default_failing_its_schema(lib: Any) -> Any:
    """A replaced default is still checked by the value schema."""
    marker = lib.Optional("b", default=1)
    schema = _warm(lib.Schema({marker: int}), {})
    marker.default = lambda: "x"
    return schema


def reassigned_default_coerced(lib: Any) -> Any:
    """A replaced default is still coerced by the value schema."""
    marker = lib.Optional("b", default=1)
    schema = _warm(lib.Schema({marker: lib.Coerce(str)}), {})
    marker.default = lambda: 5
    return schema


def reassigned_nested_default(lib: Any) -> Any:
    """A default replaced on a marker inside a nested mapping."""
    marker = lib.Optional("b", default=1)
    schema = _warm(lib.Schema({"n": {marker: int}}), {"n": {}})
    marker.default = lambda: 5
    return schema


def extended_reassigned_default(lib: Any) -> Any:
    """``extend`` keeps the marker, so a default replaced later reaches the result."""
    marker = lib.Optional("b", default=1)
    schema = _warm(lib.Schema({marker: int}).extend({"c": int}), {"c": 1})
    marker.default = lambda: 5
    return schema


def deep_copied_reassigned_default(lib: Any) -> Any:
    """A deep copy reads the original's marker, before and after it is hot."""
    marker = lib.Optional("b", default=1)
    schema = _warm(copy.deepcopy(_warm(lib.Schema({marker: int}), {})), {})
    marker.default = lambda: 5
    return schema


def _platform_default_marker(lib: Any, base: Any, *args: Any) -> Any:
    """Build an ESPHome-style marker: a ``default`` property read from context."""

    class PlatformDefault(base):  # type: ignore[misc, valid-type]
        """A key whose default is computed from the selected platform."""

        platform = "esp32"

        @property
        def default(self) -> Any:
            """Return the selected platform's default factory, or UNDEFINED."""
            defaults = {"esp32": 4, "esp8266": 2}
            if self.platform not in defaults:
                return lib.UNDEFINED
            value = defaults[self.platform]
            return lambda: value

        @default.setter
        def default(self, value: Any) -> None:
            """Ignore the assignment the base ``__init__`` makes."""

    return PlatformDefault(*args)


def property_default_switched(lib: Any) -> Any:
    """A ``default`` property whose context changes after the build."""
    marker = _platform_default_marker(lib, lib.Optional, "pin")
    schema = _warm(lib.Schema({marker: int}), {})
    marker.platform = "esp8266"
    return schema


def property_default_declined(lib: Any) -> Any:
    """A ``default`` property that has no default for the current context."""
    marker = _platform_default_marker(lib, lib.Optional, "pin")
    schema = _warm(lib.Schema({marker: int}), {})
    marker.platform = "host"
    return schema


def property_default_required(lib: Any) -> Any:
    """A Required ``default`` property: no default for the context is an error."""
    marker = _platform_default_marker(lib, lib.Required, "pin")
    schema = _warm(lib.Schema({marker: int}), {})
    marker.platform = "host"
    return schema


def property_default_exclusive(lib: Any) -> Any:
    """An Exclusive ``default`` property fills its empty group."""
    marker = _platform_default_marker(lib, lib.Exclusive, "pin", "group")
    schema = _warm(lib.Schema({marker: int, lib.Exclusive("other", "group"): int}), {})
    marker.platform = "esp8266"
    return schema


def late_assigned_default(lib: Any) -> Any:
    """A subclass that assigns ``self.default`` after the base ``__init__``."""

    class LateDefault(lib.Optional):  # type: ignore[misc, name-defined]
        """An optional key that sets its default late."""

        def __init__(self, key: str) -> None:
            """Build without a default, then assign one."""
            super().__init__(key)
            self.default = lambda: "late"

    return _warm(lib.Schema({LateDefault("b"): str}), {})


CASES: list[tuple[Any, Any]] = [
    (basic_mapping, {"name": "app"}),
    (basic_mapping, {"name": "app", "port": 3}),
    (basic_mapping, {}),
    (basic_mapping, {"name": 5}),
    (basic_mapping, {"name": "app", "extra": 1}),
    (all_coerce_range, {"n": "5"}),
    (all_coerce_range, {"n": "20"}),
    (all_coerce_range, {"n": "x"}),
    (any_value, {"v": 1}),
    (any_value, {"v": "a"}),
    (any_value, {"v": 1.5}),
    (list_of_ints, {"items": [1, 2, 3]}),
    (list_of_ints, {"items": [1, "x", 3]}),
    (membership, {"color": "red"}),
    (membership, {"color": "blue"}),
    (nested_mapping, {"a": {"b": 1}}),
    (nested_mapping, {"a": {"b": "x"}}),
    (remove_key, {"id": 1, "note": "drop"}),
    (remove_key, {"id": 1, "note": 42}),
    (remove_key, {"id": 1}),
    (extra_key, {"id": 1, "other": "ok"}),
    (extra_key, {"id": 1, "other": 99}),
    (extra_key, {"id": 1}),
    (type_key, {"a": 1, "b": 2}),
    (type_key, {"a": "x"}),
    (type_key, {1: 2}),
    (mixed_key, {"a": 1, "k": "v"}),
    (mixed_key, {"a": 1, 2: "v"}),
    (mixed_key, {"a": 1, 2: 3}),
    (two_type_keys, {"x": "v"}),
    (callable_key, {"5": "v"}),
    (callable_key, {"x": "v"}),
    # A value failing under a key the key validator changed: the error path names
    # the key as the input holds it ("5"), not the coerced one (5).
    (callable_key, {"5": 7}),
    (callable_key_nested, {"5": {"a": 1}}),
    (callable_key_nested, {"5": {"a": "x"}}),
    (two_callable_keys, {"x": "v"}),
    (remove_extra_mapping, {"a": 1, "x": 2}),
    (literal_value, "on"),
    (literal_value, "off"),
    (set_from_list, [1, 2, 2]),
    (unordered_pair, [1, "a"]),
    (unordered_pair, ["a", 1]),
    (unordered_pair, [1, 2]),
    (nested_schema_subclass, {"device": {"name": "Lamp"}}),
    (nested_schema_subclass, {"device": {"name": 5}}),
    (extend_with_remove, {"a": 1, "b": 2}),
    (extend_with_remove, {"a": 1}),
    (extend_over_remove, {"a": 1, "b": 2}),
    (extend_over_remove, {"a": 1}),
    (some_of, 3),
    (some_of, 7),
    (reassigned_optional_default, {}),
    (reassigned_optional_default, {"b": 7}),
    (removed_optional_default, {}),
    (removed_required_default, {}),
    (removed_required_default, {"b": 7}),
    (gained_required_default, {}),
    (reassigned_inclusive_default, {}),
    (reassigned_inclusive_default, {"c": 1}),
    (reassigned_default_failing_its_schema, {}),
    (reassigned_default_coerced, {}),
    (reassigned_nested_default, {"n": {}}),
    (extended_reassigned_default, {"c": 1}),
    (deep_copied_reassigned_default, {}),
    (property_default_switched, {}),
    (property_default_switched, {"pin": 9}),
    (property_default_declined, {}),
    (property_default_required, {}),
    (property_default_exclusive, {}),
    (late_assigned_default, {}),
]


def _run(builder: Any, data: Any, lib: Any) -> Any:
    """Run a schema, returning the result or the sorted set of error paths."""
    try:
        return ("ok", builder(lib)(data))
    except lib.Invalid as exc:
        errors = exc.errors if isinstance(exc, lib.MultipleInvalid) else [exc]
        return ("error", sorted(tuple(error.path) for error in errors))


@pytest.mark.parametrize(("builder", "data"), CASES)
def test_matches_voluptuous(builder: Any, data: Any) -> None:
    """probatio agrees with voluptuous on the result, or on the error paths."""
    assert _run(builder, data, probatio) == _run(builder, data, voluptuous)


def _detail(builder: Any, data: Any, lib: Any) -> Any:
    """Run a schema, returning the result or each error's class, message, and path.

    A drop-in is judged on more than the error path: downstream code reads
    ``.msg``, ``error_message``, and the error subclass. This pins all three.
    ``str(error)`` is left out: probatio deliberately renders the path as a
    dotted trail and drops the error-type clause (ADR-015).
    """
    try:
        return ("ok", builder(lib)(data))
    except lib.Invalid as exc:
        errors = exc.errors if isinstance(exc, lib.MultipleInvalid) else [exc]
        return (
            "error",
            sorted(
                (type(e).__name__, e.error_message, [str(s) for s in e.path])
                for e in errors
            ),
        )


# Builders whose error message/class intentionally diverges from voluptuous, so
# only their error paths are compared (above), not the rendered detail. ``Any``
# lists its expected branches ("expected int or str") where voluptuous reports
# just the first ("expected int"); see issue #412. The mapping builders raise
# ``ExtraKeysInvalid`` with a "not a valid option, did you mean ...?" message on
# an unknown key, where voluptuous raises a bare ``Invalid("extra keys not
# allowed")``; a deliberate improvement that carries close-match suggestions.
# ``Literal`` reads "expected {lit}" instead of voluptuous's broken-English
# "{value} not match for {lit}", and ``Unordered`` reads "expected a sequence"
# / "expected a sequence of N items" / "item N (...) does not match any
# validator" instead of the upstream developer-speak; deliberate rewording,
# documented in the compatibility matrix.
_MESSAGE_DEVIATIONS = {
    any_value,
    basic_mapping,
    remove_key,
    literal_value,
    unordered_pair,
}

_DETAIL_CASES = [case for case in CASES if case[0] not in _MESSAGE_DEVIATIONS]


@pytest.mark.parametrize(("builder", "data"), _DETAIL_CASES)
def test_matches_voluptuous_error_detail(builder: Any, data: Any) -> None:
    """probatio agrees with voluptuous on the error class and rendered message."""
    assert _detail(builder, data, probatio) == _detail(builder, data, voluptuous)


def _matching_keys(lib: Any) -> dict[str, Any]:
    """One key of every kind that matches a data key instead of naming it."""
    return {
        "type": str,
        "callable": lib.Coerce(str),
        "validator": lib.In(["k"]),
        # Around a validator, not ``str``: a marker equals the key it holds, so
        # ``Optional(str)`` and ``str`` would be one entry of the schema.
        "marker": lib.Optional(lib.All(str)),
        "remove": lib.Remove(str),
    }


def _winning_key(lib: Any, first: str, second: str) -> list[str]:
    """What becomes of a key that both schema keys match, per value.

    The first key's value accepts only ``"first"`` and the second only
    ``"second"``, so the outcome tells which of the two the engine tried first.
    """
    keys = _matching_keys(lib)
    mapping = {keys[first]: "first", keys[second]: "second"}
    assert len(mapping) == 2
    schema = lib.Schema(mapping)

    outcomes = []
    for value in ("first", "second"):
        try:
            outcomes.append("kept" if "k" in schema({"k": value}) else "dropped")
        except lib.Invalid:
            outcomes.append("rejected")

    return outcomes


@pytest.mark.parametrize(
    ("first", "second"), list(itertools.permutations(_matching_keys(probatio), 2))
)
def test_matching_keys_are_tried_in_the_same_order(first: str, second: str) -> None:
    """Two keys that match one data key are tried in the order voluptuous tries them.

    That order is by kind (a Remove, another marker, a callable, a type), not by
    where the keys sit in the schema, so every ordered pair of kinds is checked.
    """
    assert _winning_key(probatio, first, second) == _winning_key(
        voluptuous, first, second
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda lib: {lib.Remove(str): int, str: int},
        lambda lib: {str: int, lib.Remove(str): int},
        lambda lib: {lib.Remove("k"): int, str: int},
        lambda lib: {lib.Remove("k"): int, lib.Extra: object},
    ],
    ids=["remove first", "remove last", "literal remove", "beside extra"],
)
def test_a_matching_remove_is_final_where_voluptuous_keeps_looking(build: Any) -> None:
    """A deliberate deviation: probatio drops what voluptuous lets a later key keep.

    voluptuous only marks a key a ``Remove`` matched, and keeps the entry when a
    key tried afterwards accepts it too. Pinned from both sides, so a change in
    either library shows up here and in the compatibility matrix.
    """
    assert voluptuous.Schema(build(voluptuous))({"k": 1}) == {"k": 1}
    assert probatio.Schema(build(probatio))({"k": 1}) == {}


def _through(wrap: Any, policy: str) -> Any:
    """Build a schema with a mapping behind ``wrap``, under an extra-key policy."""

    def builder(lib: Any) -> Any:
        return lib.Schema({"k": wrap(lib, {"x": int})}, extra=getattr(lib, policy))

    return builder


_WRAPPERS = {
    "nested": lambda _lib, inner: inner,
    "Any": lambda lib, inner: lib.Any(inner, str),
    "All": lambda lib, inner: lib.All(inner),
    "Maybe": lambda lib, inner: lib.Maybe(inner),
    "Maybe in Any": lambda lib, inner: lib.Any(str, lib.Maybe(inner)),
    "Any in Maybe": lambda lib, inner: lib.Maybe(lib.Any(inner, str)),
    "Schema in Maybe": lambda lib, inner: lib.Maybe(lib.Schema(inner)),
    "Msg": lambda lib, inner: lib.Msg(inner, "wrong"),
}


@pytest.mark.parametrize("wrapper", _WRAPPERS.values(), ids=_WRAPPERS)
@pytest.mark.parametrize("policy", ["PREVENT_EXTRA", "ALLOW_EXTRA", "REMOVE_EXTRA"])
def test_the_extra_policy_reaches_the_same_nested_mappings(
    wrapper: Any, policy: str
) -> None:
    """A mapping behind a validator inherits the extra-key policy where voluptuous's does."""
    builder = _through(wrapper, policy)
    for data in ({"k": {"x": 1, "y": 2}}, {"k": {"x": 1}}, {"k": None}):
        assert _run(builder, data, probatio) == _run(builder, data, voluptuous)


# Sequence elements: a ``Remove`` one compiles under the default policy whatever
# the schema says, a plain one inherits it. Each sits in a list at the top, as a
# mapping value, and behind a combinator.
_SEQUENCE_ELEMENTS = {
    "Remove": lambda lib: [lib.Remove({"a": int})],
    "nested Remove": lambda lib: [lib.Remove({"a": {"b": int}})],
    "Remove beside dict": lambda lib: [lib.Remove({"a": int}), dict],
    "plain": lambda _lib: [{"a": int}],
}

_SEQUENCE_POSITIONS = {
    "top": lambda _lib, elements: elements,
    "value": lambda _lib, elements: {"x": elements},
    "All": lambda lib, elements: {"x": lib.All(elements)},
    "Any": lambda lib, elements: {"x": lib.Any(elements, None)},
}

# A ``Remove`` beside a ``dict`` is left out of the items a strict ``Remove``
# rejects below the item: voluptuous stops there, Probatio lets ``dict`` take it
# (the documented widening for several element schemas).
_SEQUENCE_ITEMS = {
    "Remove": [{"a": 1}, {}, {"a": 1, "z": 2}, {"z": 2}, {"a": "x"}],
    "nested Remove": [{"a": {"b": 1}}, {"a": {}}, {"a": {"b": 1, "z": 2}}],
    "Remove beside dict": [{"a": 1}, {}],
    "plain": [{"a": 1}, {}, {"a": 1, "z": 2}, {"a": "x"}],
}


@pytest.mark.parametrize("position", _SEQUENCE_POSITIONS)
@pytest.mark.parametrize("element", _SEQUENCE_ELEMENTS)
def test_sequence_elements_take_the_policy_voluptuous_gives_them(
    element: str, position: str
) -> None:
    """A Remove element keeps the default policy and a plain one inherits, as in voluptuous."""
    for policy, required in itertools.product(
        ("PREVENT_EXTRA", "ALLOW_EXTRA", "REMOVE_EXTRA"), (False, True)
    ):

        def builder(
            lib: Any, *, policy: str = policy, required: bool = required
        ) -> Any:
            wrap = _SEQUENCE_POSITIONS[position]
            return lib.Schema(
                wrap(lib, _SEQUENCE_ELEMENTS[element](lib)),
                extra=getattr(lib, policy),
                required=required,
            )

        for item in _SEQUENCE_ITEMS[element]:
            data = [item] if position == "top" else {"x": [item]}
            assert _run(builder, data, probatio) == _run(builder, data, voluptuous)


# What callers pass as ``extra``: the policies, what ``int()`` reads as one, an
# int naming none, and values ``int()`` refuses. A class is among those: it is
# callable, but only a callable that is not a class is a per-key policy (a
# Probatio extension, tested in ``test_callable_extra``).
_EXTRA_ARGUMENTS = {
    "True": True,
    "False": False,
    "'1'": "1",
    "' 2 '": " 2 ",
    "2.7": 2.7,
    "5": 5,
    "-1": -1,
    "None": None,
    "'x'": "x",
    "class": int,
}


def _built_with_extra(lib: Any, extra: Any, *, extend: bool) -> Any:
    """Build a mapping schema with ``extra``, or name the exception that refused it."""
    try:
        if extend:
            return lib.Schema({"a": int}).extend({"k": {"x": int}}, extra=extra)
        return lib.Schema({"a": int, "k": {"x": int}}, extra=extra)
    except (TypeError, ValueError) as exc:
        return type(exc)


@pytest.mark.parametrize("extend", [False, True], ids=["Schema", "extend"])
@pytest.mark.parametrize("extra", _EXTRA_ARGUMENTS.values(), ids=_EXTRA_ARGUMENTS)
def test_extra_is_read_like_voluptuous(extra: Any, *, extend: bool) -> None:
    """``extra`` is converted, refused, and applied the way voluptuous does it."""
    ours = _built_with_extra(probatio, extra, extend=extend)
    theirs = _built_with_extra(voluptuous, extra, extend=extend)
    if isinstance(theirs, type):
        assert ours is theirs
        return

    assert ours.extra == theirs.extra
    for data in ({"a": 1}, {"a": 1, "b": 2}, {"a": 1, "k": {"x": 1, "y": 2}}):
        assert _run(lambda _lib, built=ours: built, data, probatio) == _run(
            lambda _lib, built=theirs: built, data, voluptuous
        )


# Each name voluptuous builds with its ``message`` decorator, with a value it
# accepts, values it rejects with the overridable error, and values it rejects
# with its fixed error (the filesystem checks keep theirs for an empty value).
# The paths are filled in from ``tmp_path`` by ``_clsoverride_values``.
_CLSOVERRIDE_NAMES = {
    "IsTrue": (1, [0, ""], []),
    "IsFalse": (0, [1, "x"], []),
    "Boolean": ("yes", ["maybe"], []),
    "Email": ("a@example.com", ["nope", 5], []),
    "Url": ("http://example.com", ["nope", 5], []),
    "FqdnUrl": ("http://example.com", ["http://localhost"], []),
    "IsFile": ("<file>", ["<dir>"], [""]),
    "IsDir": ("<dir>", ["<file>"], [""]),
    "PathExists": ("<dir>", ["<missing>"], [""]),
    "message function": ("3", ["x"], []),
}

_CLSOVERRIDE_FORMS = {
    "none": ((), {}),
    "msg positional": (("m",), {}),
    "msg keyword": ((), {"msg": "m"}),
    "clsoverride keyword": ((), {"clsoverride": "<E>"}),
    "both positional": (("m", "<E>"), {}),
    "both keyword": ((), {"msg": "m", "clsoverride": "<E>"}),
    "both None": ((), {"msg": None, "clsoverride": None}),
}


def _clsoverride_values(tmp_path: Any, value: Any) -> Any:
    """Swap a path placeholder for a real path under ``tmp_path``."""
    file = tmp_path / "file.txt"
    file.write_text("x")
    paths = {"<file>": file, "<dir>": tmp_path, "<missing>": tmp_path / "missing"}
    return str(paths[value]) if value in paths else value


def _clsoverride_factory(lib: Any, name: str) -> Any:
    """Return the validator factory ``name`` names, or a ``message``-decorated one."""
    if name != "message function":
        return getattr(lib, name)

    @lib.message("not an int")
    def isint(value: Any) -> int:
        return int(value)

    return isint


def _clsoverride_class(lib: Any, shape: str) -> type:
    """Return an override built on ``lib``, constructed by the library or by itself."""
    if shape == "plain":

        class MyInvalid(lib.Invalid):
            pass

        return MyInvalid

    class MessageOnly(lib.Invalid):
        def __init__(self, message: str) -> None:
            super().__init__(message)

    return MessageOnly


def _clsoverride_outcome(
    lib: Any, name: str, form: str, value: Any, shape: str = "plain"
) -> Any:
    """Run one value through a validator built in one form, inside a schema.

    The error is reported by class name (each library has its own ``Invalid``),
    path, message, and whether ``args`` and ``msg`` carry that message. A message
    that is not the custom ``"m"`` is reported as whether it is the one the
    validator raises when built bare: probatio words some of these defaults
    differently on purpose.
    """
    override = _clsoverride_class(lib, shape)
    args, kwargs = _CLSOVERRIDE_FORMS[form]
    swap = {"<E>": override}
    args = tuple(swap.get(arg, arg) for arg in args)
    kwargs = {key: swap.get(arg, arg) for key, arg in kwargs.items()}
    factory = _clsoverride_factory(lib, name)

    try:
        return ("ok", lib.Schema({"k": factory(*args, **kwargs)})({"k": value}))
    except lib.MultipleInvalid as exc:
        error = exc.errors[0]

    text: Any = error.error_message
    carried = error.args == (text,) and error.msg == text
    if text != "m":
        with pytest.raises(lib.MultipleInvalid) as plain:
            lib.Schema({"k": factory()})({"k": value})
        text = text == plain.value.errors[0].error_message

    return ("error", type(error).__name__, error.path, text, carried)


@pytest.mark.parametrize("shape", ["plain", "message-only constructor"])
@pytest.mark.parametrize("form", _CLSOVERRIDE_FORMS)
@pytest.mark.parametrize("name", _CLSOVERRIDE_NAMES)
def test_clsoverride_matches_voluptuous(
    tmp_path: Any, name: str, form: str, shape: str
) -> None:
    """Every call form of a message validator raises what voluptuous raises."""
    good, overridable, fixed = _CLSOVERRIDE_NAMES[name]

    for raw in [good, *overridable, *fixed]:
        value = _clsoverride_values(tmp_path, raw)
        assert _clsoverride_outcome(probatio, name, form, value, shape) == (
            _clsoverride_outcome(voluptuous, name, form, value, shape)
        ), raw


@pytest.mark.parametrize("name", _CLSOVERRIDE_NAMES)
def test_clsoverride_rejects_unknown_keywords_like_voluptuous(name: str) -> None:
    """A message validator refuses a keyword it does not know, in both libraries."""
    for lib in (probatio, voluptuous):
        with pytest.raises(TypeError):
            _clsoverride_factory(lib, name)(bogus=1)


@pytest.mark.parametrize("name", _CLSOVERRIDE_NAMES)
def test_clsoverride_outside_invalid_is_refused_where_voluptuous_raises_it(
    tmp_path: Any, name: str
) -> None:
    """A deliberate deviation: a non-``Invalid`` override fails at build, not at run.

    voluptuous raises whatever class it is handed, so a ``ValueError`` comes out of
    the schema as a generic error and anything else escapes it. Probatio refuses
    the class up front. Pinned from both sides, like the compatibility matrix.
    """
    _, overridable, _ = _CLSOVERRIDE_NAMES[name]
    value = _clsoverride_values(tmp_path, overridable[0])

    with pytest.raises(ValueError):  # noqa: PT011
        _clsoverride_factory(voluptuous, name)(clsoverride=ValueError)(value)
    with pytest.raises(probatio.SchemaError, match="subclass of Invalid"):
        _clsoverride_factory(probatio, name)(clsoverride=ValueError)


@pytest.mark.parametrize("name", _CLSOVERRIDE_NAMES)
def test_clsoverride_that_needs_more_than_the_message_fails_alike(
    tmp_path: Any, name: str
) -> None:
    """An override whose constructor needs a second argument raises TypeError in both.

    Both libraries call such a class with the message alone, so its constructor
    fails on the first value that does not validate, and the error escapes the
    schema.
    """
    _, overridable, _ = _CLSOVERRIDE_NAMES[name]
    value = _clsoverride_values(tmp_path, overridable[0])

    for lib in (voluptuous, probatio):

        class TwoArguments(lib.Invalid):  # type: ignore[misc, name-defined]
            def __init__(self, message: str, extra: str) -> None:
                super().__init__(f"{message} ({extra})")

        schema = lib.Schema({"k": _clsoverride_factory(lib, name)("m", TwoArguments)})

        with pytest.raises(TypeError):
            schema({"k": value})


# --- Introspection: reprs and the attributes code reads off a validator -------


_REPR_CASES = {
    "Msg": lambda lib: lib.Msg(int, "bad"),
    "Msg with cls": lambda lib: lib.Msg(int, "bad", cls=lib.RangeInvalid),
    "Msg quoting": lambda lib: lib.Msg(int, "it's"),
    "Msg without message": lambda lib: lib.Msg(int, None),
    "Msg of a dict": lambda lib: lib.Msg({"a": int}, "m"),
    "Msg of a Schema": lambda lib: lib.Msg(lib.Schema({"a": int}), "m"),
    "Msg of a nested Schema": lambda lib: lib.Msg(lib.Schema(lib.Schema(int)), "m"),
    "Msg of a validator": lambda lib: lib.Msg(lib.Any(int, str), "m"),
    "Msg of a literal": lambda lib: lib.Msg("abc", "m"),
    "Msg of a list": lambda lib: lib.Msg(["a", 1], "m"),
    "Number": lambda lib: lib.Number(),
    "Number with bounds": lambda lib: lib.Number(precision=6, scale=2),
    "Number with msg": lambda lib: lib.Number(
        precision=6, scale=2, msg="x", yield_decimal=True
    ),
    "Number with empty msg": lambda lib: lib.Number(msg=""),
    "Set": lambda lib: lib.Set(),
    "Set with msg": lambda lib: lib.Set(msg="x"),
    "Unique": lambda lib: lib.Unique(),
    "Unique with msg": lambda lib: lib.Unique(msg="x"),
    "SomeOf min": lambda lib: lib.SomeOf([int, str], min_valid=1),
    "SomeOf max with msg": lambda lib: lib.SomeOf([int, str], max_valid=1, msg="x"),
    "SomeOf both": lambda lib: lib.SomeOf([int, str], min_valid=0, max_valid=1),
    "SomeOf max zero": lambda lib: lib.SomeOf([int, str], min_valid=0, max_valid=0),
    "SomeOf tuple": lambda lib: lib.SomeOf((int, str), min_valid=1),
    "SomeOf of a dict": lambda lib: lib.SomeOf(
        [{"a": int}, lib.Range(min=1)], min_valid=1, msg="it's"
    ),
    "Unordered": lambda lib: lib.Unordered([int, str]),
    "Unordered with msg": lambda lib: lib.Unordered([int, str], msg="x"),
    "Unordered tuple": lambda lib: lib.Unordered((int, str)),
    "Unordered of a dict": lambda lib: lib.Unordered([{"a": int}, lib.Coerce(int)]),
}


@pytest.mark.parametrize("build", _REPR_CASES.values(), ids=_REPR_CASES)
def test_repr_matches_voluptuous(build: Any) -> None:
    """The validator reprs the same as voluptuous, up to the error module's name."""
    ours = repr(build(probatio)).replace("probatio.error.", "voluptuous.error.")

    assert ours == repr(build(voluptuous))


def test_default_to_exposes_default_value_like_voluptuous() -> None:
    """``DefaultTo.default_value`` is the factory, and replacing it changes the default."""
    for lib in (voluptuous, probatio):
        default_to = lib.DefaultTo(list)
        assert default_to.default_value() == []
        assert default_to.default_value() is not default_to.default_value()

        default_to.default_value = lambda: 9
        assert default_to(None) == 9
        assert repr(default_to) == "DefaultTo(9)"


def test_default_to_keeps_default_in_step_with_default_value() -> None:
    """``default`` and ``default_value`` are one factory, whichever is assigned."""
    default_to = probatio.DefaultTo(5)
    assert default_to.default is default_to.default_value

    default_to.default = lambda: 7
    assert default_to.default_value() == 7
    assert default_to(None) == 7


def test_msg_exposes_schema_like_voluptuous() -> None:
    """``Msg.schema`` is the compiled Schema, and ``_schema`` the one given."""
    for lib in (voluptuous, probatio):
        wrapped = lib.Msg(int, "bad")
        assert isinstance(wrapped.schema, lib.Schema)
        assert wrapped.schema.schema is int
        assert wrapped._schema is int

        given = lib.Schema(int)
        assert lib.Msg(given, "bad").schema.schema is given
        assert lib.Msg(given, "bad")._schema is given


def test_assigning_msg_schema_changes_validation_like_voluptuous() -> None:
    """A replaced ``Msg.schema`` is what validation then runs, in both libraries."""
    for lib in (voluptuous, probatio):
        wrapped = lib.Msg(int, "bad")
        wrapped.schema = lib.Schema(str)

        assert wrapped("x") == "x"
        with pytest.raises(lib.Invalid, match="bad"):
            wrapped(1)


def test_some_of_with_max_valid_zero_has_no_upper_bound_like_voluptuous() -> None:
    """``SomeOf(..., max_valid=0)`` caps at the number of validators, not at zero."""
    for lib in (voluptuous, probatio):
        schema = lib.Schema(lib.SomeOf([int, lib.Range(min=0)], max_valid=0))
        assert schema(5) == 5


def test_boolean_takes_its_value_by_keyword_like_voluptuous() -> None:
    """``Boolean()(v="yes")`` reads the keyword the same in both libraries."""
    for lib in (voluptuous, probatio):
        assert lib.Boolean()(v="yes") is True
