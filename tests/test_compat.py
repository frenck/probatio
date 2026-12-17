"""Tests for the voluptuous drop-in compatibility layer."""

from __future__ import annotations

import inspect
import subprocess
import sys
import warnings
from typing import TYPE_CHECKING

import pytest

import probatio
from probatio import error
from probatio._vol_shim.schema_builder import _compile_scalar
from probatio.compat import install_as_voluptuous

if TYPE_CHECKING:
    import types
    from collections.abc import Iterator

_VOLUPTUOUS_KEYS = [
    "voluptuous",
    "voluptuous.error",
    "voluptuous.humanize",
    "voluptuous.validators",
    "voluptuous.schema_builder",
]


def test_compile_scalar_type() -> None:
    """A type scalar validates instances and rejects others with TypeInvalid."""
    validate = _compile_scalar(int)
    assert validate([], 5) == 5
    with pytest.raises(error.TypeInvalid):
        validate(["p"], "x")


def test_compile_scalar_callable_ok_and_value_error() -> None:
    """A non-class callable scalar runs and maps ValueError to ValueInvalid."""

    def to_int(value: object) -> int:
        return int(value)  # type: ignore[arg-type, call-overload]

    coerce = _compile_scalar(to_int)
    assert coerce([], "5") == 5
    with pytest.raises(error.ValueInvalid):
        coerce([], "x")


def test_compile_scalar_callable_repaths_invalid() -> None:
    """A callable that raises Invalid has the current path prepended."""

    def picky(_value: object) -> object:
        message = "nope"
        raise error.Invalid(message)

    with pytest.raises(error.Invalid) as caught:
        _compile_scalar(picky)(["a"], 1)
    assert caught.value.path == ["a"]


def test_compile_scalar_value() -> None:
    """A plain value scalar matches by equality, else ScalarInvalid."""
    validate = _compile_scalar("on")
    assert validate([], "on") == "on"
    with pytest.raises(error.ScalarInvalid):
        validate([], "off")


@pytest.fixture
def _restore_voluptuous() -> Iterator[None]:
    """Snapshot and restore the voluptuous sys.modules entries around a test."""
    snapshot = {key: sys.modules.get(key) for key in _VOLUPTUOUS_KEYS}
    try:
        yield
    finally:
        for key, module in snapshot.items():
            if module is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = module


@pytest.mark.usefixtures("_restore_voluptuous")
def test_install_as_voluptuous_aliases_modules() -> None:
    """install_as_voluptuous makes voluptuous resolve to Probatio and its parts."""
    install_as_voluptuous()

    import voluptuous  # noqa: PLC0415
    from voluptuous import schema_builder  # noqa: PLC0415

    # The form dependencies actually use must resolve off sys.modules alone.
    from voluptuous.schema_builder import _compile_scalar as imported  # noqa: PLC0415

    # voluptuous is a distinct shim module, not probatio itself, but its names
    # resolve to probatio's.
    assert voluptuous is not probatio
    assert voluptuous.Schema is probatio.Schema
    assert sys.modules["voluptuous.error"].Invalid is error.Invalid
    # The internal helper that dependencies import directly is present and works.
    assert schema_builder._compile_scalar(int)([], 7) == 7
    assert imported(int)([], 7) == 7
    assert schema_builder.Schema is probatio.Schema


@pytest.mark.usefixtures("_restore_voluptuous")
def test_shim_exposes_only_voluptuous_surface() -> None:
    """The embedded surface table matches the pinned voluptuous, so it cannot rot."""
    import importlib  # noqa: PLC0415

    # Drop any shim registration so the real voluptuous loads from disk, not a
    # leftover shim from another test.
    for key in [
        k for k in sys.modules if k == "voluptuous" or k.startswith("voluptuous.")
    ]:
        del sys.modules[key]
    voluptuous = pytest.importorskip("voluptuous")
    util = importlib.import_module("voluptuous.util")
    schema_builder = importlib.import_module("voluptuous.schema_builder")
    err = importlib.import_module("voluptuous.error")
    validators = importlib.import_module("voluptuous.validators")

    from probatio._vol_shim import _surface  # noqa: PLC0415

    public = set(probatio.__all__)

    def real(mod: object) -> set[str]:
        """The voluptuous module's public names that probatio also provides."""
        return {name for name in public if hasattr(mod, name)}

    assert set(_surface.TOP) == real(voluptuous)
    assert set(_surface.UTIL) == real(util)
    assert set(_surface.SCHEMA_BUILDER) == real(schema_builder)
    assert set(_surface.ERROR) == real(err)
    assert set(_surface.VALIDATORS) == real(validators)


@pytest.mark.usefixtures("_restore_voluptuous")
def test_probatio_only_names_are_not_importable_via_the_shim() -> None:
    """A probatio addition is not reachable through the voluptuous shim."""
    install_as_voluptuous()
    import voluptuous  # noqa: PLC0415
    import voluptuous.validators  # noqa: PLC0415

    # CreditCard, Alias, and Immutable are probatio additions voluptuous never had.
    # to_json_schema is one probatio resolves on first access, like __version__.
    for name in (
        "CreditCard",
        "Alias",
        "Immutable",
        "TypedDictSchema",
        "to_json_schema",
    ):
        assert not hasattr(voluptuous, name)
        assert not hasattr(voluptuous.validators, name)


def test_shim_resolves_the_version_only_when_read() -> None:
    """The shim leaves ``__version__`` lazy, as probatio does, and still serves it."""
    import probatio._vol_shim as shim  # noqa: PLC0415

    assert "__version__" not in vars(shim)
    assert "__version__" in shim.__all__
    assert shim.__version__ == probatio.__version__


def test_install_as_voluptuous_skips_the_package_metadata() -> None:
    """Installing the shim does not import the metadata reader the version needs."""
    code = (
        "import sys\n"
        "from probatio.compat import install_as_voluptuous\n"
        "install_as_voluptuous()\n"
        "import voluptuous\n"
        "assert 'importlib.metadata' not in sys.modules, 'metadata imported'\n"
        "assert voluptuous.__version__\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603 - a fixed program run by this interpreter


@pytest.mark.usefixtures("_restore_voluptuous")
def test_install_as_voluptuous_is_quiet_when_not_shadowing() -> None:
    """With no voluptuous already imported, install does not warn."""
    sys.modules.pop("voluptuous", None)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a warning would raise
        install_as_voluptuous()


@pytest.mark.usefixtures("_restore_voluptuous")
def test_install_as_voluptuous_warns_when_shadowing_real_voluptuous() -> None:
    """A real voluptuous already imported is shadowed, with a RuntimeWarning."""
    import types  # noqa: PLC0415

    sys.modules["voluptuous"] = types.ModuleType(
        "voluptuous"
    )  # stand-in for the real one
    with pytest.warns(RuntimeWarning, match="shadowing"):
        install_as_voluptuous()


@pytest.mark.usefixtures("_restore_voluptuous")
def test_subclass_call_raising_value_error_matches_voluptuous() -> None:
    """A Range subclass whose ``__call__`` raises ValueError fails like it does in voluptuous."""
    # Drop any shim registration so the real voluptuous loads from disk.
    for key in [
        k for k in sys.modules if k == "voluptuous" or k.startswith("voluptuous.")
    ]:
        del sys.modules[key]
    voluptuous = pytest.importorskip("voluptuous")

    def outcome(library: object) -> tuple[str, list[str]]:
        """Validate an odd number against an even-only Range and describe the error."""

        class Even(library.Range):  # type: ignore[name-defined]
            """A range that only takes even numbers, rejecting with a ValueError."""

            def __call__(self, value: int) -> int:
                """Run the range check, then reject odd numbers."""
                value = super().__call__(value)
                if value % 2:
                    message = "must be even"
                    raise ValueError(message)
                return value

        with pytest.raises(library.MultipleInvalid) as caught:  # type: ignore[attr-defined]
            library.Schema({"n": Even(min=0)})({"n": 3})

        (error,) = caught.value.errors
        return type(error).__name__, [str(segment) for segment in error.path]

    assert outcome(probatio) == outcome(voluptuous)


# Annotations that say nothing to a caller: a parameter voluptuous types like this
# has no narrower contract for probatio to keep.
_UNTYPED_ANNOTATIONS = frozenset(
    {"Any", "Any | None", "Optional[Any]", "Schemable", "'Schemable'", "_empty"}
)
# Where probatio stays at ``Any`` against a narrower voluptuous annotation, on purpose.
_LOOSER_THAN_VOLUPTUOUS = {
    # voluptuous says ``object``, which accepts exactly what ``Any`` accepts.
    ("Object", "cls"),
}
# The methods besides ``__init__`` whose signatures are part of the shared surface.
_COMPARED_METHODS = ("__call__", "extend", "infer", "prepend", "add")


def _annotation_text(annotation: object) -> str:
    """Render an annotation as comparable text, with no ``typing.`` prefix or quotes."""
    if annotation is inspect.Parameter.empty:
        return "_empty"
    return str(annotation).replace("typing.", "").strip("'")


def _shared_signatures(
    voluptuous: types.ModuleType,
) -> Iterator[tuple[str, inspect.Signature, inspect.Signature]]:
    """Yield ``(label, voluptuous signature, probatio signature)`` across the surface."""
    from probatio._vol_shim import _surface  # noqa: PLC0415

    for name in sorted(_surface.TOP):
        theirs, ours = getattr(voluptuous, name), getattr(probatio, name)
        if not callable(theirs):
            continue

        pairs = [(name, theirs, ours)]
        if inspect.isclass(theirs):
            pairs = [(name, theirs.__init__, ours.__init__)]
            pairs.extend(
                (f"{name}.{method}", getattr(theirs, method), getattr(ours, method))
                for method in _COMPARED_METHODS
                if method in vars(theirs) and hasattr(ours, method)
            )

        for label, their_function, our_function in pairs:
            try:
                signatures = (
                    inspect.signature(their_function),
                    inspect.signature(our_function),
                )
            except (TypeError, ValueError):
                # A builtin slot, or a marker instance (``Self``) that is not a
                # function, has no signature to compare.
                continue
            yield label, *signatures


@pytest.mark.usefixtures("_restore_voluptuous")
def test_no_annotation_is_looser_than_voluptuous() -> None:
    """No shared parameter or return is ``Any`` in probatio where voluptuous is narrower."""
    # Drop any shim registration so the real voluptuous loads from disk.
    for key in [
        k for k in sys.modules if k == "voluptuous" or k.startswith("voluptuous.")
    ]:
        del sys.modules[key]
    voluptuous = pytest.importorskip("voluptuous")

    looser = []
    allowed = set()
    for label, theirs, ours in _shared_signatures(voluptuous):
        our_parameters = list(ours.parameters.values())
        for position, their_parameter in enumerate(theirs.parameters.values()):
            their_text = _annotation_text(their_parameter.annotation)
            if their_parameter.name == "self" or their_text in _UNTYPED_ANNOTATIONS:
                continue

            # Matched by name, else by position: a positional parameter may be
            # named differently (voluptuous's ``v`` is probatio's ``value``).
            our_parameter = ours.parameters.get(their_parameter.name) or (
                our_parameters[position] if position < len(our_parameters) else None
            )
            if our_parameter is None:
                continue
            if _annotation_text(our_parameter.annotation) in _UNTYPED_ANNOTATIONS:
                if (label, their_parameter.name) in _LOOSER_THAN_VOLUPTUOUS:
                    allowed.add((label, their_parameter.name))
                else:
                    looser.append((label, their_parameter.name, their_text))

        their_return = _annotation_text(theirs.return_annotation)
        our_return = _annotation_text(ours.return_annotation)
        if their_return not in {*_UNTYPED_ANNOTATIONS, "None"} and our_return in {
            "Any",
            "_empty",
        }:
            looser.append((label, "<return>", their_return))

    assert looser == []
    # An entry that no longer matches anything is stale; drop it from the list.
    assert allowed == _LOOSER_THAN_VOLUPTUOUS
