"""Lazy schema building: defer the compile walk to first validation.

Under ``BuildPolicy.LAZY`` a top-level ``Schema`` stores its declaration and
compiles it on first validation instead of at construction, so a schema that is
built but never validated never pays to build. The default is ``EAGER`` (the
voluptuous parity), so these tests opt in per case and restore it after.
"""

from __future__ import annotations

import copy
import gc
import pickle
import threading
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict
from typing import Any as TypingAny

import pytest

import probatio.schema
from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    REMOVE_EXTRA,
    All,
    Any,
    BuildPolicy,
    Coerce,
    CompilePolicy,
    DataclassSchema,
    Optional,
    Range,
    Required,
    Schema,
    Self,
    TypedDictSchema,
    get_build_policy,
    get_compile_policy,
    set_build_policy,
    set_compile_policy,
)
from probatio.error import MultipleInvalid, SchemaError

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Node(TypedDict):
    """A self-referential TypedDict, at module level so its annotation resolves."""

    value: int
    children: list[_Node]


class _Prepared(dict[TypingAny, TypingAny]):
    """A plain dict that a weak reference can point at."""


class _PreparedSchema(Schema):
    """Compile a prepared copy of the declaration, then expose the declaration.

    The shape of ESPHome's ``cv.Schema``: what ``Schema.__init__`` receives differs
    from what ``schema``, ``required`` and ``extra`` read once it returned. Every key
    is made optional for the compile, and the attributes are then set to the
    declaration, required, allowing extra keys. Building from those would accept
    an unknown key and reject a missing one, the reverse of what was compiled.
    """

    def __init__(self, schema: dict[TypingAny, TypingAny], **kwargs: TypingAny) -> None:
        """Compile every key optional, then reassign all three attributes."""
        prepared = _Prepared({Optional(key): value for key, value in schema.items()})
        super().__init__(prepared, **kwargs)
        self.schema = schema
        self.required = True
        self.extra = ALLOW_EXTRA


class _ReassigningSchema(Schema):
    """Keep the arguments for the compile, then point every attribute elsewhere."""

    def __init__(self, *args: TypingAny, **kwargs: TypingAny) -> None:
        """Build from the arguments, then reassign all three attributes."""
        super().__init__(*args, **kwargs)
        self.schema = {Required("b"): str}
        self.required = True
        self.extra = PREVENT_EXTRA


class _NormalizingSchema(Schema):
    """Normalize the settings as they are assigned, the way a property would.

    ``required`` reads back as always on, and ``__setattr__`` adds a key to any
    ``schema`` assigned. An eager build compiles what the attributes hold once they
    are set, so a deferred one has to as well, not the raw arguments.
    """

    @property
    def required(self) -> bool:
        """Every key is required, whatever was passed."""
        return True

    @required.setter
    def required(self, value: bool) -> None:
        """Ignore the passed value."""

    def __setattr__(self, name: str, value: TypingAny) -> None:
        """Add an ``extra`` key to every mapping assigned to ``schema``."""
        if name == "schema":
            value = {**value, "extra": str}
        super().__setattr__(name, value)


class _MarkedSchema(_PreparedSchema):
    """Post-process the validated result in an overriding ``__call__``."""

    def __call__(self, data: TypingAny, **kwargs: TypingAny) -> TypingAny:
        """Validate through ``Schema.__call__``, then mark the result."""
        result = super().__call__(data, **kwargs)
        return {**result, "marked": True}


class _SelfCheckingSchema(_PreparedSchema):
    """Validate a sample before ``__init__`` returns."""

    def __init__(self, schema: dict[TypingAny, TypingAny], **kwargs: TypingAny) -> None:
        """Build as the parent does, then validate an empty mapping."""
        super().__init__(schema, **kwargs)
        self.sample = self({})


def _outcome(schema: Schema, data: TypingAny) -> TypingAny:
    """Return what validating ``data`` gives: the result, or the error's text."""
    try:
        return schema(data)
    except MultipleInvalid as exc:
        return f"error: {exc}"


def _eager_and_lazy(build: TypingAny) -> tuple[TypingAny, TypingAny]:
    """Build one schema under EAGER and one under LAZY, restoring the policy after."""
    original = get_build_policy()
    try:
        set_build_policy(BuildPolicy.EAGER)
        eager = build()
        set_build_policy(BuildPolicy.LAZY)
        lazy = build()
    finally:
        set_build_policy(original)
    return eager, lazy


@pytest.fixture
def lazy() -> Iterator[None]:
    """Run a test under the LAZY build policy, restoring EAGER afterwards."""
    set_build_policy(BuildPolicy.LAZY)
    try:
        yield
    finally:
        set_build_policy(BuildPolicy.EAGER)


def test_policy_defaults_to_eager() -> None:
    """The process starts EAGER, so the drop-in construct-time errors hold."""
    assert get_build_policy() is BuildPolicy.EAGER


def test_set_build_policy_rejects_a_non_policy() -> None:
    """A stray value fails loudly rather than silently disabling lazy building."""
    with pytest.raises(TypeError, match="BuildPolicy"):
        set_build_policy("lazy")  # type: ignore[arg-type]


def test_eager_builds_at_construction() -> None:
    """Under the default policy a schema is compiled when it is built."""
    schema = Schema({Required("a"): int})
    assert schema._built is True


@pytest.mark.usefixtures("lazy")
def test_lazy_defers_until_first_validation() -> None:
    """A lazy schema is not built at construction, and builds on first call."""
    schema = Schema({Required("port"): All(Coerce(int), Range(min=1, max=65535))})
    assert schema._built is False
    assert schema({"port": "8080"}) == {"port": 8080}
    assert schema._built is True


@pytest.mark.usefixtures("lazy")
def test_lazy_result_matches_eager() -> None:
    """Deferring the build changes nothing about the validated result."""
    spec = {
        Required("a"): int,
        Optional("b", default="x"): str,
        Optional("c"): [All(Coerce(int), Range(min=0))],
    }
    set_build_policy(BuildPolicy.EAGER)
    eager = Schema(spec)({"a": 1, "c": ["2", "3"]})
    set_build_policy(BuildPolicy.LAZY)
    lazy = Schema(spec)({"a": 1, "c": ["2", "3"]})
    assert lazy == eager == {"a": 1, "b": "x", "c": [2, 3]}


@pytest.mark.usefixtures("lazy")
def test_lazy_still_reports_validation_errors() -> None:
    """A missing required key still fails, just on first validation."""
    schema = Schema({Required("x"): int})
    with pytest.raises(MultipleInvalid):
        schema({})


@pytest.mark.usefixtures("lazy")
def test_lazy_defers_a_malformed_schema_error_to_first_use() -> None:
    """A definition error is not raised at construction, but still raised on use."""
    schema = Schema({Required(Optional("y")): int})  # two presence markers
    assert schema._built is False
    with pytest.raises(SchemaError, match="two presence markers"):
        schema({"y": 1})


@pytest.mark.usefixtures("lazy")
def test_lazy_recursive_self_builds_on_first_call() -> None:
    """A recursive Self schema takes the recursive path on its deferred first call."""
    tree = Schema({Required("v"): int, Optional("kids", default=list): [Self]})
    assert tree({"v": 1, "kids": [{"v": 2, "kids": []}]}) == {
        "v": 1,
        "kids": [{"v": 2, "kids": []}],
    }


@pytest.mark.usefixtures("lazy")
def test_lazy_nested_schema_builds_with_its_parent() -> None:
    """A lazy schema reused as a value builds when its parent is first validated."""
    inner = Schema({Required("n"): int})
    outer = Schema({Required("a"): inner})
    assert inner._built is False
    assert outer({"a": {"n": 5}}) == {"a": {"n": 5}}
    assert inner._built is True


@pytest.mark.usefixtures("lazy")
def test_lazy_combinator_branch_is_built_eagerly() -> None:
    """A combinator compiles its branches at its own construction, even under LAZY."""
    schema = Schema({Required("v"): Any(int, str)})
    assert schema({"v": "x"}) == {"v": "x"}
    with pytest.raises(MultipleInvalid):
        schema({"v": 1.5})


@pytest.mark.usefixtures("lazy")
def test_lazy_dataclass_schema_is_eager() -> None:
    """A DataclassSchema constructs its instance-building engine at build time."""

    @dataclass
    class Point:
        x: int
        y: int

    schema = DataclassSchema(Point)
    assert schema._built is True
    assert schema({"x": 1, "y": 2}) == Point(1, 2)


@pytest.mark.usefixtures("lazy")
def test_lazy_typeddict_schema_defers_and_validates() -> None:
    """A TypedDictSchema defers its own build and validates the same on first use."""

    class Movie(TypedDict):
        title: str
        year: int

    schema = TypedDictSchema(Movie)
    assert schema._built is False
    assert schema({"title": "x", "year": 2020}) == {"title": "x", "year": 2020}
    with pytest.raises(MultipleInvalid):
        schema({"title": "x", "year": "2020"})


@pytest.mark.usefixtures("lazy")
def test_lazy_recursive_typeddict_schema_defers_and_validates() -> None:
    """A deferred self-referential TypedDictSchema resolves its recursive field."""
    schema = TypedDictSchema(_Node)
    assert schema._built is False
    data = {"value": 1, "children": [{"value": 2, "children": []}]}
    assert schema(data) == data
    with pytest.raises(MultipleInvalid):
        schema({"value": 1, "children": [{"value": "x", "children": []}]})


@pytest.mark.usefixtures("lazy")
def test_lazy_compile_forces_the_build() -> None:
    """Eagerly compiling a lazy schema builds it first, then generates."""
    schema = Schema({Required("a"): int}).compile()
    assert schema._built is True
    assert schema({"a": 1}) == {"a": 1}


@pytest.mark.usefixtures("lazy")
def test_lazy_introspection_does_not_force_a_build() -> None:
    """Reading the declaration, extending, and rendering stay lazy."""
    schema = Schema({Required("a"): int})
    assert schema.schema == {Required("a"): int}
    assert str(schema).startswith("{")
    extended = schema.extend({Optional("b"): str})
    assert schema._built is False
    assert extended._built is False
    assert extended({"a": 1, "b": "x"}) == {"a": 1, "b": "x"}


@pytest.mark.usefixtures("lazy")
def test_ensure_built_is_idempotent() -> None:
    """Building twice is a no-op the second time (the built steady state is lock-free)."""
    schema = Schema({Required("a"): int})
    schema({"a": 1})
    engine = schema._compiled
    schema({"a": 2})
    assert schema._compiled is engine


@pytest.mark.usefixtures("lazy")
def test_concurrent_first_validation_of_a_recursive_combinator_self_is_safe() -> None:
    """Racing the first validation of a lazy recursive combinator-Self schema is safe.

    ``__call__`` dispatches on ``_uses_self``, which a deferred build sets. If the
    build were not serialized before that dispatch, a thread could read a stale
    ``_uses_self`` and skip the active-root setup a combinator-deferred ``Self``
    needs, raising instead of validating. Building in ``__call__`` closes that.
    """
    data = {"next": {"next": None}}
    errors: list[Exception] = []
    for _ in range(25):  # fresh instances widen the one-time first-call window
        schema = Schema({Optional("next"): Any(Self, None)})
        barrier = threading.Barrier(8)

        def run(schema: Schema = schema, barrier: threading.Barrier = barrier) -> None:
            barrier.wait()  # release all threads into the first call together
            try:
                assert schema(data) == data
            except Exception as exc:  # noqa: BLE001 - any raise is the failure mode
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert not errors, errors


# The inputs that tell the prepared declaration apart from the reassigned one: a
# missing key the compile made optional, an unknown key it rejects, a bad value.
_PREPARED_CASES = [{}, {"a": 1}, {"a": 1, "zzz": 2}, {"a": "x"}]


@pytest.mark.usefixtures("lazy")
def test_lazy_subclass_defers_until_first_validation() -> None:
    """A Schema subclass defers its build under LAZY, like a plain Schema."""
    schema = _PreparedSchema({"a": int})
    assert schema._built is False
    assert schema({"a": 1}) == {"a": 1}
    assert schema._built is True


def test_lazy_subclass_validates_exactly_as_eager() -> None:
    """Reassigned attributes do not leak into a deferred subclass's build."""
    eager, lazy = _eager_and_lazy(lambda: _PreparedSchema({"a": int}))
    assert eager._built is True
    assert lazy._built is False
    for data in _PREPARED_CASES:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert _outcome(lazy, {}) == {}
    assert str(_outcome(lazy, {"a": 1, "zzz": 2})).startswith(
        "error: not a valid option"
    )


def test_lazy_subclass_with_passed_settings_validates_as_eager() -> None:
    """``required`` and ``extra`` passed to a deferred subclass are the ones it builds."""

    eager, lazy = _eager_and_lazy(
        lambda: _ReassigningSchema({Required("a"): int}, False, REMOVE_EXTRA)
    )
    for data in [{}, {"a": 1, "zzz": 2}]:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert _outcome(lazy, {"a": 1, "zzz": 2}) == {"a": 1}


def test_lazy_subclass_normalizing_settings_validates_as_eager() -> None:
    """A deferred subclass builds the settings as normalized on assignment."""
    eager, lazy = _eager_and_lazy(lambda: _NormalizingSchema({"a": int}))
    assert lazy._built is False
    for data in [{}, {"a": 1}, {"a": 1, "extra": "x"}, {"a": 1, "extra": 2}]:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert str(_outcome(lazy, {"a": 1})).startswith("error: required key not provided")


def test_lazy_subclass_with_unreadable_settings_builds_from_the_snapshot() -> None:
    """A deferred subclass never reads the live settings once it saved them."""

    class _ForgettingSchema(Schema):
        """Back ``required`` by state that is dropped once construction is done."""

        @property
        def required(self) -> bool:
            """Read the temporary backing value."""
            return self._required

        @required.setter
        def required(self, value: bool) -> None:
            """Store the backing value."""
            self._required = value

        def __init__(self, schema: TypingAny) -> None:
            """Build, then drop the backing state."""
            super().__init__(schema, required=True)
            del self._required

    eager, lazy = _eager_and_lazy(lambda: _ForgettingSchema({"a": int}))
    assert lazy._built is False
    for data in [{}, {"a": 1}]:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert str(_outcome(lazy, {})).startswith("error: required key not provided")


def test_lazy_subclass_overriding_call_runs_the_override() -> None:
    """A deferred subclass's own ``__call__`` runs, directly and nested as a value."""
    eager, lazy = _eager_and_lazy(lambda: _MarkedSchema({"a": int}))
    for data in _PREPARED_CASES:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert lazy({}) == {"marked": True}

    _, nested = _eager_and_lazy(lambda: _MarkedSchema({"a": int}))
    outer = Schema({Required("inner"): nested})
    assert outer({"inner": {"a": 1}}) == {"inner": {"a": 1, "marked": True}}
    assert nested._built is True


def test_lazy_subclass_validating_in_init_builds_from_its_arguments() -> None:
    """A subclass that validates in ``__init__`` builds there, from its arguments."""
    eager, lazy = _eager_and_lazy(lambda: _SelfCheckingSchema({"a": int}))
    assert lazy._built is True
    assert lazy.sample == eager.sample == {}
    assert "_deferred_declaration" not in lazy.__dict__
    for data in _PREPARED_CASES:
        assert _outcome(lazy, data) == _outcome(eager, data), data


def test_extending_a_deferred_subclass_keeps_its_type_and_defers() -> None:
    """``extend`` before first use returns the subclass, still deferred, as eager."""
    eager, lazy = _eager_and_lazy(lambda: _PreparedSchema({"a": int}))
    set_build_policy(BuildPolicy.LAZY)
    try:
        extended = lazy.extend({"b": str})
    finally:
        set_build_policy(BuildPolicy.EAGER)
    assert type(extended) is _PreparedSchema
    assert lazy._built is False
    assert extended._built is False
    # ``extend`` reads the live attributes, under either policy alike.
    eager_extended = eager.extend({"b": str})
    for data in [{}, {"b": "x"}, {"b": 1}, {"a": 1, "zzz": 2}]:
        assert _outcome(extended, data) == _outcome(eager_extended, data), data
    assert extended({"b": "x"}) == {"b": "x"}


@pytest.mark.usefixtures("lazy")
def test_compile_on_a_deferred_subclass_builds_from_its_arguments() -> None:
    """``compile()`` builds a deferred subclass from its arguments, then generates."""
    schema = _PreparedSchema({"a": int}).compile()
    assert schema._built is True
    assert "_deferred_declaration" not in schema.__dict__
    assert schema._compiled.__name__ == "_validate"
    assert schema({}) == {}
    with pytest.raises(MultipleInvalid, match="not a valid option"):
        schema({"a": 1, "zzz": 2})


@pytest.mark.usefixtures("lazy")
@pytest.mark.parametrize("flag", [True, False])
def test_compile_flag_builds_a_subclass_at_construction(flag: bool) -> None:  # noqa: FBT001
    """An explicit ``compile=`` builds a subclass at once, even under LAZY."""
    schema = _PreparedSchema({"a": int}, compile=flag)
    assert schema._built is True
    assert "_deferred_declaration" not in schema.__dict__
    assert schema({}) == {}


@pytest.mark.usefixtures("lazy")
def test_deferred_subclass_compiles_under_auto_once_hot() -> None:
    """A deferred subclass counts its calls under AUTO and compiles at the threshold."""
    original = get_compile_policy()
    set_compile_policy(CompilePolicy.AUTO)
    try:
        schema = _PreparedSchema({"a": int})
        for _ in range(probatio.schema._AUTO_COMPILE_THRESHOLD):
            assert schema({"a": 1}) == {"a": 1}
    finally:
        set_compile_policy(original)

    assert schema._compiled.__name__ == "_validate"
    with pytest.raises(MultipleInvalid, match="not a valid option"):
        schema({"a": 1, "zzz": 2})


def test_deferred_subclass_resolves_self_to_itself() -> None:
    """A ``Self`` inside a deferred subclass recurses into the subclass's own build."""
    eager, lazy = _eager_and_lazy(lambda: _PreparedSchema({"v": int, "kids": [Self]}))
    cases = [
        {"v": 1, "kids": [{"v": 2, "kids": []}]},
        {"kids": [{}]},
        {"v": 1, "kids": [{"zzz": 1}]},
    ]
    for data in cases:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert _outcome(lazy, {"kids": [{}]}) == {"kids": [{}]}


def test_deferred_bare_self_subclass_raises_as_eager() -> None:
    """A deferred bare ``Self`` stays a definition error after ``schema`` is reassigned."""
    with pytest.raises(SchemaError, match="not a schema on its own"):
        _ReassigningSchema(Self)

    set_build_policy(BuildPolicy.LAZY)
    try:
        lazy = _ReassigningSchema(Self)
    finally:
        set_build_policy(BuildPolicy.EAGER)
    with pytest.raises(SchemaError, match="not a schema on its own"):
        lazy({"b": "x"})


def test_deferred_recursive_subclass_survives_reassigning_schema_to_self() -> None:
    """A deferred recursive mapping builds even once ``schema`` reads as ``Self``."""

    class _HidingSchema(Schema):
        """Build a recursive mapping, then put ``Self`` on ``schema``."""

        def __init__(self, schema: TypingAny) -> None:
            """Build from the mapping, then reassign ``schema``."""
            super().__init__(schema)
            self.schema = Self

    eager, lazy = _eager_and_lazy(
        lambda: _HidingSchema({"v": int, Optional("kids"): [Self]})
    )
    for data in [{"v": 1, "kids": [{"v": 2}]}, {"v": 1, "kids": [{"v": "x"}]}]:
        assert _outcome(lazy, data) == _outcome(eager, data), data
    assert _outcome(lazy, {"v": 1, "kids": [{"v": 2}]}) == {"v": 1, "kids": [{"v": 2}]}


def test_deferred_subclass_nested_as_a_value_builds_from_its_arguments() -> None:
    """A deferred subclass reused as a value builds with its parent, as eager would."""
    eager, lazy = _eager_and_lazy(
        lambda: Schema({Required("inner"): _PreparedSchema({"a": int})})
    )
    inner = lazy.schema[Required("inner")]
    assert inner._built is False
    for data in [{"inner": {}}, {"inner": {"a": 1, "zzz": 2}}]:
        assert _outcome(lazy, {**data}) == _outcome(eager, data), data
    assert inner._built is True
    assert "_deferred_declaration" not in inner.__dict__


@pytest.mark.usefixtures("lazy")
def test_concurrent_first_validation_of_a_deferred_subclass_is_safe() -> None:
    """Threads racing a deferred subclass's first call all see its eager result."""
    errors: list[Exception] = []
    for _ in range(25):  # fresh instances widen the one-time first-call window
        schema = _PreparedSchema({"a": int})
        barrier = threading.Barrier(8)

        def run(schema: Schema = schema, barrier: threading.Barrier = barrier) -> None:
            barrier.wait()  # release all threads into the first call together
            try:
                assert schema({}) == {}
                with pytest.raises(MultipleInvalid, match="not a valid option"):
                    schema({"zzz": 1})
            except Exception as exc:  # noqa: BLE001 - any raise is the failure mode
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert "_deferred_declaration" not in schema.__dict__
    assert not errors, errors


@pytest.mark.usefixtures("lazy")
def test_a_deferred_subclass_survives_pickle_and_copy() -> None:
    """A pickled or copied deferred subclass builds from the same arguments."""
    schema = _PreparedSchema({"a": int})
    clones = [
        pickle.loads(pickle.dumps(schema)),  # noqa: S301 - our own bytes
        copy.copy(schema),
        copy.deepcopy(schema),
    ]
    for clone in clones:
        assert clone._built is False
        assert clone({}) == {}
        with pytest.raises(MultipleInvalid, match="not a valid option"):
            clone({"zzz": 1})
    assert schema._built is False


@pytest.mark.usefixtures("lazy")
def test_repr_of_a_deferred_subclass_does_not_build_it() -> None:
    """``repr`` shows the live attributes, as eager does, and leaves the build alone."""
    schema = _PreparedSchema({"a": int})
    assert repr(schema).startswith(
        "<Schema({'a': <class 'int'>}, extra=ALLOW_EXTRA, required=True) object at"
    )
    assert schema._built is False


@pytest.mark.usefixtures("lazy")
def test_lazy_defers_a_malformed_subclass_error_to_every_use() -> None:
    """A malformed subclass raises on first use, and again from the same arguments."""
    schema = _ReassigningSchema({Required(Optional("y")): int})
    assert schema._built is False
    for _ in range(2):
        with pytest.raises(SchemaError, match="two presence markers"):
            schema({"y": 1})
    assert schema._built is False


def test_eager_raises_a_malformed_subclass_error_at_construction() -> None:
    """Under EAGER a malformed subclass still fails where it is defined."""
    with pytest.raises(SchemaError, match="two presence markers"):
        _ReassigningSchema({Required(Optional("y")): int})


@pytest.mark.usefixtures("lazy")
def test_voluptuous_hook_warning_still_fires_for_a_deferred_subclass() -> None:
    """The compile-hook warning fires at class definition, and the subclass defers."""
    with pytest.warns(UserWarning, match="_compile_dict"):

        class Hooked(Schema):
            """Override a compile hook Probatio never calls."""

            def _compile_dict(self, schema: TypingAny) -> TypingAny:
                """Stand in for the voluptuous hook."""
                return schema  # pragma: no cover - never called

    schema = Hooked({"a": int})
    assert schema._built is False
    assert schema({"a": 1}) == {"a": 1}


@pytest.mark.usefixtures("lazy")
def test_a_built_subclass_releases_its_arguments() -> None:
    """Once built, a deferred subclass keeps nothing of the arguments it compiled."""
    schema = _PreparedSchema({"a": int})
    prepared = weakref.ref(schema._deferred_declaration[0])
    assert prepared() is not None
    schema({"a": 1})
    gc.collect()
    assert "_deferred_declaration" not in schema.__dict__
    assert prepared() is None


@pytest.mark.usefixtures("lazy")
def test_a_plain_schema_keeps_no_declaration_copy() -> None:
    """A deferred plain Schema builds from its live attributes, so it keeps no copy."""
    schema = Schema({Required("a"): int})
    assert "_deferred_declaration" not in schema.__dict__
    schema.extra = ALLOW_EXTRA
    assert schema({"a": 1, "zzz": 2}) == {"a": 1, "zzz": 2}
