"""Tests for when a marker's ``default`` is read: at validation time, when missing.

The engines hold the marker, not a copy of its default, so a default reassigned
after the schema is built applies, and a ``default`` property is computed afresh
on each validation that finds the key missing. Which markers are read at all is
decided once at build by ``reads_default_live``.

Every test validates a few times before and after a change, so the ``--lazy-auto``
lane (which compiles a schema on its second call) runs the generated engine too.
"""

from __future__ import annotations

import copy
import dataclasses
import threading
from typing import Any

import pytest

from probatio import (
    UNDEFINED,
    Alias,
    Coerce,
    DataclassSchema,
    Exclusive,
    Inclusive,
    Invalid,
    Marker,
    MultipleInvalid,
    Optional,
    Required,
    Schema,
)
from probatio._compile import reads_default_live

# Enough calls to take a ``--lazy-auto`` schema past its compile threshold.
_WARM_UP_CALLS = 3


def _validate(schema: Schema, data: dict[str, Any]) -> Any:
    """Validate ``data`` several times and return the last result."""
    result = None
    for _ in range(_WARM_UP_CALLS):
        result = schema(dict(data))
    return result


def _error_paths(schema: Schema, data: dict[str, Any]) -> list[list[Any]]:
    """Return the error paths ``data`` fails with."""
    with pytest.raises(MultipleInvalid) as caught:
        _validate(schema, data)
    return [error.path for error in caught.value.errors]


# The ESPHome shape: a marker whose default is a property computed from runtime
# context (the target platform, the loaded components), not a fixed value.
_CONTEXT: dict[str, Any] = {}


class PlatformDefault(Optional):
    """An optional key whose default depends on the current platform."""

    def __init__(self, key: str, **defaults: Any) -> None:
        """Remember the default per platform; ``default`` picks one when read."""
        super().__init__(key)
        self._defaults = defaults

    @property  # type: ignore[override]
    def default(self) -> Any:
        """Return a factory for the current platform's default, or ``UNDEFINED``."""
        if _CONTEXT.get("platform") not in self._defaults:
            return UNDEFINED
        value = self._defaults[_CONTEXT["platform"]]
        return lambda: value

    @default.setter
    def default(self, value: Any) -> None:
        """Ignore the assignment ``Optional.__init__`` makes."""


class LateDefault(Optional):
    """An optional key that sets its default after the base ``__init__``."""

    def __init__(self, key: str) -> None:
        """Build without a default, then assign one."""
        super().__init__(key)
        self.default = lambda: "late"


@pytest.fixture(autouse=True)
def _clear_context() -> Any:
    """Start every test with no platform selected."""
    _CONTEXT.clear()
    yield
    _CONTEXT.clear()


@pytest.mark.parametrize(
    "marker_type", [Optional, Required, Inclusive], ids=lambda kind: kind.__name__
)
def test_a_reassigned_default_applies_to_the_next_validation(marker_type: Any) -> None:
    """A default changed after the build is the one the next validation fills in."""
    extra = ("group",) if marker_type is Inclusive else ()
    marker = marker_type("b", *extra, default=1)
    schema = Schema({marker: int})
    assert _validate(schema, {}) == {"b": 1}

    marker.default = lambda: 5

    assert _validate(schema, {}) == {"b": 5}
    assert _validate(schema, {"b": 7}) == {"b": 7}


def test_an_optional_default_set_to_undefined_leaves_the_key_out() -> None:
    """An optional key whose default is removed after the build stays absent."""
    marker = Optional("b", default=1)
    schema = Schema({marker: int})
    _validate(schema, {})

    marker.default = UNDEFINED

    assert _validate(schema, {}) == {}


def test_a_required_key_that_loses_its_default_is_reported_missing() -> None:
    """A Required default removed after the build makes a missing key an error."""
    marker = Required("b", default=1)
    schema = Schema({marker: int})
    _validate(schema, {})

    marker.default = UNDEFINED

    assert _error_paths(schema, {}) == [["b"]]


def test_a_required_key_that_gains_a_default_is_filled_in() -> None:
    """A Required marker given a default after the build fills a missing key."""
    marker = Required("b")
    schema = Schema({marker: int})
    assert _error_paths(schema, {}) == [["b"]]

    marker.default = lambda: 5

    assert _validate(schema, {}) == {"b": 5}


def test_an_optional_key_built_without_a_default_does_not_gain_one() -> None:
    """A plain optional marker built with no default ignores one assigned later.

    A documented deviation from voluptuous: reading every optional key's marker
    on every validation would cost the common case.
    """
    marker = Optional("b")
    schema = Schema({marker: int})
    _validate(schema, {})

    marker.default = lambda: 5

    assert _validate(schema, {}) == {}


def test_an_exclusive_default_is_read_when_its_group_is_empty() -> None:
    """An Exclusive member's default, reassigned later, fills an empty group."""
    marker = Exclusive("b", "group", default=1)
    schema = Schema({marker: int, Exclusive("c", "group"): int})
    _validate(schema, {})

    marker.default = lambda: 5

    assert _validate(schema, {}) == {"b": 5}
    assert _validate(schema, {"c": 1}) == {"c": 1}


def test_an_alias_default_is_read_at_validation_time() -> None:
    """An Alias default reassigned after the build applies, removed it leaves."""
    marker = Alias("b", "bee", default=1)
    schema = Schema({marker: int})
    _validate(schema, {})

    marker.default = lambda: 5
    assert _validate(schema, {}) == {"b": 5}

    marker.default = UNDEFINED
    assert _validate(schema, {}) == {}


def test_a_reassigned_default_is_validated_by_the_value_schema() -> None:
    """A default that changed is still coerced and checked like any value."""
    marker = Optional("b", default=1)
    schema = Schema({marker: Coerce(str)})
    _validate(schema, {})

    marker.default = lambda: 5
    assert _validate(schema, {}) == {"b": "5"}

    strict = Schema({marker: int})
    marker.default = lambda: "x"
    assert _error_paths(strict, {}) == [["b"]]


def test_a_reassigned_default_reaches_a_nested_mapping() -> None:
    """A marker inside a nested mapping is read when the inner key is missing."""
    marker = Optional("b", default=1)
    schema = Schema({"n": {marker: int}})
    _validate(schema, {"n": {}})

    marker.default = lambda: 5

    assert _validate(schema, {"n": {}}) == {"n": {"b": 5}}


def test_an_extended_schema_reads_the_same_marker() -> None:
    """``extend`` keeps the marker object, so a later default reaches it."""
    marker = Optional("b", default=1)
    extended = Schema({marker: int}).extend({"c": int})
    _validate(extended, {"c": 1})

    marker.default = lambda: 5

    assert _validate(extended, {"c": 1}) == {"c": 1, "b": 5}


def test_a_default_property_is_computed_on_each_validation() -> None:
    """A property default follows the runtime context it reads, and may decline."""
    schema = Schema({PlatformDefault("pin", esp32=4, esp8266=2): int})

    assert _validate(schema, {}) == {}

    _CONTEXT["platform"] = "esp32"
    assert _validate(schema, {}) == {"pin": 4}

    _CONTEXT["platform"] = "esp8266"
    assert _validate(schema, {}) == {"pin": 2}
    assert _validate(schema, {"pin": 9}) == {"pin": 9}


def test_a_default_set_after_the_base_init_applies() -> None:
    """A subclass that assigns ``self.default`` after ``__init__`` gets it filled."""
    schema = Schema({LateDefault("b"): str})

    assert _validate(schema, {}) == {"b": "late"}


def _counting_marker() -> tuple[Optional, list[int]]:
    """Build a marker whose ``default`` property counts how often it is read."""
    reads: list[int] = []

    class Counting(Optional):
        """An optional key that records each read of its default."""

        @property  # type: ignore[override]
        def default(self) -> Any:
            """Record the read and return a factory."""
            reads.append(1)
            return lambda: len(reads)

        @default.setter
        def default(self, value: Any) -> None:
            """Ignore the assignment ``Optional.__init__`` makes."""

    return Counting("b"), reads


def test_a_default_is_read_once_per_validation_and_only_when_missing() -> None:
    """The default is read once for a missing key, and not at all when present."""
    marker, reads = _counting_marker()
    schema = Schema({marker: int, "a": int})
    assert reads == []

    for _ in range(_WARM_UP_CALLS):
        schema({"a": 0, "b": 1})
    assert reads == []

    for calls in range(1, _WARM_UP_CALLS + 1):
        assert schema({"a": 0}) == {"a": 0, "b": calls}


def test_a_raising_default_property_raises_only_when_the_key_is_missing() -> None:
    """A ``default`` that raises propagates unchanged, and only when it is read."""

    class Broken(Optional):
        """An optional key whose default cannot be computed."""

        @property  # type: ignore[override]
        def default(self) -> Any:
            """Fail to compute the default."""
            message = "no platform selected"
            raise RuntimeError(message)

        @default.setter
        def default(self, value: Any) -> None:
            """Ignore the assignment ``Optional.__init__`` makes."""

    schema = Schema({Broken("b"): int})

    assert _validate(schema, {"b": 1}) == {"b": 1}
    with pytest.raises(RuntimeError, match="no platform selected"):
        schema({})


def test_an_invalid_raised_by_a_default_property_is_reported() -> None:
    """An ``Invalid`` from a ``default`` aborts validation, like a raising factory."""

    class Refusing(Optional):
        """An optional key whose default refuses the current context."""

        @property  # type: ignore[override]
        def default(self) -> Any:
            """Refuse with a validation error."""
            message = "pick a platform first"
            raise Invalid(message)

        @default.setter
        def default(self, value: Any) -> None:
            """Ignore the assignment ``Optional.__init__`` makes."""

    schema = Schema({"n": {Refusing("b"): int}})

    with pytest.raises(MultipleInvalid) as caught:
        schema({"n": {}})
    assert [(e.path, e.msg) for e in caught.value.errors] == [
        (["n"], "pick a platform first")
    ]


def test_a_deep_copy_reads_the_original_markers_cold_and_hot() -> None:
    """A deep copy of a built schema reads the original's markers, cold or hot.

    The schema is validated once first, so it is built under a lazy build policy
    too: an unbuilt copy builds from its own copy of ``schema.schema`` instead.
    """
    marker = Optional("b", default=1)
    schema = Schema({marker: int})
    schema({})
    cold = copy.deepcopy(schema)
    hot = copy.deepcopy(schema)
    _validate(hot, {})

    marker.default = lambda: 5

    assert _validate(cold, {}) == {"b": 5}
    assert _validate(hot, {}) == {"b": 5}
    assert _validate(schema, {}) == {"b": 5}


def test_a_deep_copy_shares_the_mapping_validator() -> None:
    """``deepcopy`` of a mapping validator returns the validator itself."""
    validator = Schema({"a": int}, compile=False)._compiled

    assert copy.deepcopy(validator) is validator


def test_a_deep_copy_still_validates_on_its_own() -> None:
    """Beyond the markers, a deep copy is a schema of its own that validates alike."""
    schema = Schema({Required("a"): int, Optional("b", default=list): [int]})
    clone = copy.deepcopy(schema)

    first = _validate(clone, {"a": 1})
    second = _validate(clone, {"a": 1})

    assert first == {"a": 1, "b": []}
    assert first["b"] is not second["b"]
    assert clone.schema is not schema.schema
    assert _error_paths(clone, {}) == [["a"]]


def test_threads_sharing_a_schema_each_get_a_valid_default() -> None:
    """Threads validating one schema while its default changes never fail.

    Each result holds one of the defaults that were set; reading the marker at
    validation time adds no shared mutable state to the schema.
    """
    marker = Optional("b", default=0)
    schema = Schema({marker: int, "a": int})
    workers = 8
    rounds = 300
    start = threading.Barrier(workers + 1)
    results: list[Any] = []
    failures: list[BaseException] = []
    guard = threading.Lock()

    def validate() -> None:
        """Validate repeatedly, recording the default each result carries."""
        start.wait()
        seen: list[Any] = []
        try:
            seen.extend(schema({"a": 1})["b"] for _ in range(rounds))
        except BaseException as error:  # noqa: BLE001 - reported below
            with guard:
                failures.append(error)
        with guard:
            results.extend(seen)

    threads = [threading.Thread(target=validate) for _ in range(workers)]
    for thread in threads:
        thread.start()

    start.wait()
    for value in range(1, rounds):
        marker.default = lambda value=value: value
    for thread in threads:
        thread.join()

    assert failures == []
    assert len(results) == workers * rounds
    assert set(results) <= set(range(rounds))


def test_a_dataclass_field_whose_default_is_removed_still_constructs() -> None:
    """A field left without a value defers to the interpreted constructor.

    The fused validate-and-construct function needs a value for every field. When
    the optional key's marker no longer has a default, it must bail instead of
    calling the constructor with an unassigned local; the interpreted path then
    lets the dataclass fill in its own default.
    """

    @dataclasses.dataclass
    class Point:
        """A point with an optional coordinate."""

        x: int
        y: int = 0

    schema = DataclassSchema(Point)
    inner = schema.schema.validators[0].schema
    marker = next(key for key in inner if key == "y")
    assert _validate(schema, {"x": 1}) == Point(1, 0)

    marker.default = UNDEFINED

    assert _validate(schema, {"x": 1}) == Point(1, 0)
    assert _validate(schema, {"x": 1, "y": 2}) == Point(1, 2)


class _SlottedOptional(Optional):
    """An optional marker whose ``default`` lives in a slot, a data descriptor."""

    __slots__ = ("default",)


class _ClassDefault(Optional):
    """An optional marker whose default is a class attribute."""

    default = staticmethod(lambda: 3)


class _ClassDefaultOnly(Optional):
    """A marker that never sets ``default`` on the instance, only on the class."""

    default = staticmethod(lambda: 3)

    def __init__(self, key: str) -> None:
        """Skip ``Optional.__init__``, which would shadow the class attribute."""
        Marker.__init__(self, key)


class _HookedMeta(type):
    """A metaclass that refuses any lookup of ``default`` on its classes."""

    def __getattribute__(cls, name: str) -> Any:
        """Fail loudly if the build asks the class for ``default``."""
        if name == "default":
            message = "the build must not ask the metaclass"
            raise AssertionError(message)
        return super().__getattribute__(name)


class _HookedOptional(Optional, metaclass=_HookedMeta):
    """An optional marker whose class runs a hook on a ``default`` lookup."""


@pytest.mark.parametrize(
    ("marker", "required", "expected"),
    [
        (Required("a"), True, True),
        (Optional("a"), False, False),
        (Optional("a", default=1), False, True),
        (PlatformDefault("a"), False, True),
        (_SlottedOptional("a"), False, True),
        (_ClassDefault("a"), False, False),
        (_ClassDefaultOnly("a"), False, True),
        (_HookedOptional("a"), False, False),
        (_HookedOptional("a", default=1), False, True),
    ],
    ids=[
        "required",
        "optional",
        "optional-with-default",
        "property",
        "slots",
        "class-attribute-shadowed",
        "class-attribute",
        "metaclass-hook",
        "metaclass-hook-with-default",
    ],
)
def test_which_markers_are_read_live(
    marker: Any, *, required: bool, expected: bool
) -> None:
    """The predicate mirrors attribute lookup from the class and instance dicts."""
    assert reads_default_live(marker, required=required) is expected


def test_a_slotted_marker_gains_a_default_assigned_later() -> None:
    """A ``__slots__`` default is a data descriptor, so it is always read."""
    marker = _SlottedOptional("b")
    schema = Schema({marker: int})
    assert _validate(schema, {}) == {}

    marker.default = lambda: 5

    assert _validate(schema, {}) == {"b": 5}


def test_a_class_attribute_default_follows_attribute_lookup() -> None:
    """A class-level default applies only where ``marker.default`` would see it."""
    shadowed = Schema({_ClassDefault("b"): int})
    visible = Schema({_ClassDefaultOnly("b"): int})

    assert _validate(shadowed, {}) == {}
    assert _validate(visible, {}) == {"b": 3}


@pytest.mark.parametrize("base", [Optional, Required], ids=["Optional", "Required"])
def test_a_marker_class_that_cannot_be_hashed_still_builds(base: type) -> None:
    """A marker subclass whose metaclass forbids hashing is inspected, not hashed."""

    class Unhashable(type):
        """A metaclass whose classes cannot be put in a set."""

        __hash__ = None  # type: ignore[assignment]

    class Odd(base, metaclass=Unhashable):  # type: ignore[misc, valid-type]
        """An ordinary marker of such a class."""

    schema = Schema({Odd("a", default=1): int})

    # Several calls, so the lane that compiles a hot schema generates code too.
    for _ in range(3):
        assert schema({}) == {"a": 1}
