"""Tests for the warning about voluptuous compile hooks Probatio never calls.

voluptuous builds a schema through private methods on ``Schema`` and through
``__voluptuous_compile__`` on a schema node, so overriding them changes how it
validates. Probatio's compiler calls none of them; these pin that it says so,
once, pointing at the caller's code, and that validation is unaffected.
"""

from __future__ import annotations

import inspect
import subprocess
import sys
import warnings
from typing import Any

import pytest

from probatio import Any as AnyOf
from probatio import MultipleInvalid, Object, Range, Schema

HOOK_WARNING = "Probatio never calls the voluptuous compile hook"

SCHEMA_HOOKS = [
    "_compile",
    "_compile_dict",
    "_compile_list",
    "_compile_mapping",
    "_compile_object",
    "_compile_sequence",
    "_compile_set",
    "_compile_tuple",
    "__voluptuous_compile__",
]


def _hooked(path: Any, value: Any) -> str:  # noqa: ARG001
    """Stand in for what a voluptuous compile hook would return."""
    return "hooked"


@pytest.mark.parametrize("hook", SCHEMA_HOOKS)
def test_a_subclass_overriding_a_compile_hook_warns(hook: str) -> None:
    """Defining a Schema subclass with a voluptuous compile hook warns, naming it."""
    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:
        subclass = type("Lenient", (Schema,), {hook: lambda *_: _hooked})

    (warning,) = caught
    message = str(warning.message)
    assert f"Lenient.{hook}" in message
    assert "validates as a plain Schema" in message
    assert "__probatio_validate__" in message
    assert subclass(int)(5) == 5


def test_a_subclass_overriding_several_hooks_warns_for_each() -> None:
    """Each overridden hook gets its own warning, in a stable order."""
    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:

        class Lenient(Schema):
            """Override two of voluptuous's compile methods."""

            def _compile_mapping(self, schema: Any, invalid_msg: Any = None) -> Any:  # noqa: ARG002
                """Replace mapping compilation, as voluptuous would honor."""
                return _hooked

            def _compile(self, schema: Any) -> Any:  # noqa: ARG002
                """Replace compilation, as voluptuous would honor."""
                return _hooked

    messages = [str(warning.message) for warning in caught]
    assert len(messages) == 2
    assert "Lenient._compile," in messages[0]
    assert "Lenient._compile_mapping," in messages[1]


def test_the_warning_points_at_the_class_statement() -> None:
    """The warning reports the caller's file and the line of its class statement."""
    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:

        class Lenient(Schema):
            """Override voluptuous's top-level compile method."""

            def _compile(self, schema: Any) -> Any:  # noqa: ARG002
                """Replace compilation, as voluptuous would honor."""
                return _hooked

    (warning,) = caught
    assert warning.filename == __file__
    assert warning.lineno == inspect.getsourcelines(Lenient)[1]


def test_the_subclass_still_validates_as_a_plain_schema() -> None:
    """The override is ignored: the subclass accepts and rejects like Schema."""
    with pytest.warns(UserWarning, match=HOOK_WARNING):

        class Lenient(Schema):
            """Override voluptuous's top-level compile method."""

            def _compile(self, schema: Any) -> Any:  # noqa: ARG002
                """Replace compilation, as voluptuous would honor."""
                return _hooked

    assert Lenient(int)(5) == 5
    assert Lenient({"port": int})({"port": 80}) == {"port": 80}
    with pytest.raises(MultipleInvalid):
        Lenient(int)("five")


def test_a_plain_subclass_does_not_warn() -> None:
    """A subclass that overrides none of the hooks defines silently."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        class Plain(Schema):
            """Add a helper, override nothing voluptuous compiles through."""

            def describe(self) -> str:
                """Name the schema."""
                return "plain"

    assert Plain(int)(5) == 5


def test_a_subclass_of_a_parameterized_schema_still_warns() -> None:
    """Deriving from ``Schema[int]`` warns, without asking the metaclass anything."""
    asked: list[str] = []

    class Watching(type):
        """Record every attribute lookup on the classes it creates."""

        def __getattribute__(cls, name: str) -> Any:
            """Record the lookup, then answer it as type does."""
            asked.append(name)
            return super().__getattribute__(name)

    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:

        class Lenient(Schema[int], metaclass=Watching):
            """Override a hook through a parameterized base."""

            def _compile(self, schema: Any) -> Any:  # noqa: ARG002
                """Replace compilation, as voluptuous would honor."""
                return _hooked

    assert asked == []
    (warning,) = caught
    assert "Lenient._compile," in str(warning.message)
    assert type.__dict__["__mro__"].__get__(Lenient) == (Lenient, Schema, object)
    assert Lenient(int)(5) == 5


def test_overriding_a_method_probatio_uses_does_not_warn() -> None:
    """An override of one of Probatio's own build methods is not a voluptuous hook."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        class Tuned(Schema):
            """Override the Probatio methods that build and compile a schema."""

            def _build(self) -> None:
                """Build the way Schema does."""
                super()._build()

            def _compile_from(self, interpreted: Any) -> Any:
                """Compile the way Schema does."""
                return super()._compile_from(interpreted)

    assert Tuned(int)(5) == 5


def test_a_subclass_of_a_warned_class_does_not_warn_again() -> None:
    """Only the class that defines the hook warns, not the classes inheriting it."""
    with pytest.warns(UserWarning, match=HOOK_WARNING):

        class Lenient(Schema):
            """Override voluptuous's top-level compile method."""

            def _compile(self, schema: Any) -> Any:  # noqa: ARG002
                """Replace compilation, as voluptuous would honor."""
                return _hooked

    with warnings.catch_warnings():
        warnings.simplefilter("error")

        class Stricter(Lenient):
            """Inherit the hook, add nothing."""

    assert Stricter(int)(5) == 5


def test_a_custom_metaclass_is_not_asked_for_the_class_dictionary() -> None:
    """The check reads the class dictionary without running metaclass code."""
    asked: list[str] = []

    class Watching(type):
        """Record every attribute lookup on the classes it creates."""

        def __getattribute__(cls, name: str) -> Any:
            """Record the lookup, then answer it as type does."""
            asked.append(name)
            return super().__getattribute__(name)

    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:

        class Lenient(Schema, metaclass=Watching):
            """Override voluptuous's top-level compile method."""

            def _compile(self, schema: Any) -> Any:  # noqa: ARG002
                """Replace compilation, as voluptuous would honor."""
                return _hooked

    assert asked == []
    (warning,) = caught
    assert "Lenient._compile," in str(warning.message)
    assert warning.filename == __file__


def test_probatio_own_subclasses_do_not_warn() -> None:
    """Importing every Probatio module, and using its Schema subclasses, stays silent."""
    script = """
import dataclasses, importlib, pkgutil, typing

import probatio
from probatio import DataclassSchema, Schema, TypedDictSchema

for module in pkgutil.walk_packages(probatio.__path__, "probatio."):
    importlib.import_module(module.name)


@dataclasses.dataclass
class Point:
    x: int


class Movie(typing.TypedDict):
    title: str


DataclassSchema(Point)({"x": 1})
TypedDictSchema(Movie)({"title": "Alien"})
# Walk the whole tree: ``DataclassSchema`` subclasses Schema through a private base.
subclasses, pending = set(), [Schema]
while pending:
    for cls in pending.pop().__subclasses__():
        subclasses.add(cls.__name__)
        pending.append(cls)
assert subclasses >= {"DataclassSchema", "TypedDictSchema"}
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-W", "error", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_a_validator_with_voluptuous_compile_warns_once_per_class() -> None:
    """A callable node with ``__voluptuous_compile__`` warns at build, once per class."""

    class Hooked:
        """A validator voluptuous would compile through its hook."""

        def __voluptuous_compile__(self, schema: Any) -> Any:
            """Replace compilation, as voluptuous would honor."""
            return _hooked

        def __call__(self, value: Any) -> Any:
            """Validate as Probatio does: run the callable."""
            return value

    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:
        results = (
            Schema({"a": Hooked()})({"a": 1}),
            Schema([Hooked()])([1]),
            AnyOf(Hooked(), int)(1),
        )

    assert results == ({"a": 1}, [1], 1)
    (warning,) = caught
    assert "Hooked.__voluptuous_compile__" in str(warning.message)
    assert warning.filename == __file__


def test_a_literal_and_a_class_with_voluptuous_compile_warn() -> None:
    """A non-callable node and a class node with the hook warn too."""

    class Marker:
        """A non-callable object with the hook: a literal to Probatio."""

        def __voluptuous_compile__(self, schema: Any) -> Any:
            """Replace compilation, as voluptuous would honor."""
            return _hooked

    class Kind:
        """A class with the hook as a classmethod: a type check to Probatio."""

        @classmethod
        def __voluptuous_compile__(cls, schema: Any) -> Any:
            """Replace compilation, as voluptuous would honor."""
            return _hooked

    marker = Marker()
    kind = Kind()
    with pytest.warns(UserWarning, match=HOOK_WARNING) as caught:
        results = (Schema(marker)(marker), Schema(Kind)(kind))

    assert results == (marker, kind)
    marker_message, kind_message = (str(warning.message) for warning in caught)
    assert ".Marker.__voluptuous_compile__," in marker_message
    assert ".Kind.__voluptuous_compile__," in kind_message


def test_a_probatio_validator_subclass_with_voluptuous_compile_warns() -> None:
    """A subclass of a built-in validator that adds the hook warns and still validates."""

    class HookedRange(Range):
        """Keep Range's validation, add voluptuous's hook."""

        def __voluptuous_compile__(self, schema: Any) -> Any:
            """Replace compilation, as voluptuous would honor."""
            return _hooked

    with pytest.warns(UserWarning, match=HOOK_WARNING):
        accepted = Schema(HookedRange(min=1))(5)

    assert accepted == 5
    with pytest.raises(MultipleInvalid):
        Schema(HookedRange(min=1))(0)


def test_plain_nodes_do_not_warn() -> None:
    """Types, literals, callables, and built-in validators build silently."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        schema = Schema({"a": int, "b": "on", "c": len, "d": Range(min=0), "e": None})
        assert schema({"a": 1, "b": "on", "c": "x", "d": 2, "e": None})


def _hook(_self: object, _schema: object) -> object:
    """Stand in for a voluptuous compile hook; Probatio never calls it."""
    return None


class _HookedDict(dict[str, object]):
    """A mapping schema that carries the hook."""

    __voluptuous_compile__ = _hook


class _HookedList(list[object]):
    """A list schema that carries the hook."""

    __voluptuous_compile__ = _hook


class _HookedTuple(tuple[object, ...]):
    """A tuple schema that carries the hook."""

    __slots__ = ()
    __voluptuous_compile__ = _hook


class _HookedSet(set[object]):
    """A set schema that carries the hook."""

    __voluptuous_compile__ = _hook


class _HookedObject(Object):
    """An object schema that carries the hook."""

    __voluptuous_compile__ = _hook


@pytest.mark.parametrize(
    "node",
    [
        _HookedDict(a=int),
        _HookedList([int]),
        _HookedTuple((int,)),
        _HookedSet({int}),
        _HookedObject({"a": int}),
    ],
    ids=["dict", "list", "tuple", "set", "Object"],
)
def test_a_container_subclass_with_voluptuous_compile_warns(node: object) -> None:
    """A mapping or sequence schema of a class with the hook is not passed over."""
    with pytest.warns(UserWarning, match="__voluptuous_compile__"):
        Schema(node, compile=False)


def test_plain_containers_do_not_warn() -> None:
    """A plain dict, list, tuple and set carry no hook and are not asked."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        Schema({"a": [int], "b": (int,), "c": {int}}, compile=False)


def test_a_hooked_class_that_cannot_be_hashed_still_builds() -> None:
    """A class whose metaclass forbids hashing is warned about, not put in a set."""

    class Unhashable(type):
        """A metaclass whose classes cannot be hashed."""

        __hash__ = None  # type: ignore[assignment]

    class Hooked(metaclass=Unhashable):
        """A callable validator of such a class, with the hook."""

        __voluptuous_compile__ = _hook

        def __call__(self, value: object) -> object:
            """Hand the value back."""
            return value

    with pytest.warns(UserWarning, match="__voluptuous_compile__"):
        schema = Schema(Hooked(), compile=False)

    assert schema(5) == 5


def test_an_unhashable_list_subclass_still_builds() -> None:
    """A list schema whose metaclass forbids hashing is compared by identity."""

    class Unhashable(type):
        """A metaclass whose classes cannot be hashed."""

        __hash__ = None  # type: ignore[assignment]

    class Odd(list[object], metaclass=Unhashable):
        """A list schema of such a class, without the hook."""

    assert Schema(Odd([int]), compile=False)([1]) == [1]


def test_a_warning_turned_into_an_error_raises_on_every_build() -> None:
    """A build that raised the warning as an error does not pass silently next time."""

    class Hooked:
        """A callable validator with the hook."""

        __voluptuous_compile__ = _hook

        def __call__(self, value: object) -> object:
            """Hand the value back."""
            return value

    with warnings.catch_warnings():
        warnings.simplefilter("error")

        for _ in range(2):
            with pytest.raises(UserWarning, match="__voluptuous_compile__"):
                Schema(Hooked(), compile=False)


def test_a_class_that_fails_on_attribute_lookup_still_builds() -> None:
    """A class whose own code raises when asked for the hook is taken to have none."""

    class Fragile(type):
        """A metaclass that refuses every unknown attribute loudly."""

        def __getattr__(cls, name: str) -> object:
            """Raise something other than ``AttributeError``."""
            message = f"no {name} here"
            raise RuntimeError(message)

    class Odd(list[object], metaclass=Fragile):
        """A list schema of such a class."""

    with warnings.catch_warnings():
        warnings.simplefilter("error")

        assert Schema(Odd([int]), compile=False)([1]) == [1]
