"""Tests that generated code is visible: in tracebacks and to ``inspect``.

The compiled variant executes source it generates. Each compiled source gets a
filename of its own. In Python's development mode it is also registered in
``linecache``, for as long as a function built from it can still run, so a traceback
through generated code shows its lines and ``inspect.getsource`` reads them back.
"""

from __future__ import annotations

import gc
import inspect
import linecache
import os
import subprocess
import sys
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

import probatio
from probatio import DataclassSchema, Required, Schema, _codegen
from probatio._codegen import _compile_source, define_function

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@dataclass
class _Point:
    x: int
    y: int = 0


def _explode(value: Any) -> Any:
    """Raise an exception the engine does not catch, so it escapes the fast path."""
    raise KeyError(value)


@pytest.fixture(autouse=True)
def _fresh_code_cache() -> Iterator[None]:
    """Clear the code cache around each test.

    Registration happens on a cache miss only. A source compiled earlier in the
    session is a hit that never registers, and one registered here must not leak a
    registered code object into the rest of the session.
    """
    _compile_source.cache_clear()
    yield
    _compile_source.cache_clear()


@pytest.fixture
def registering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switch source registration on, as Python's development mode does."""
    monkeypatch.setattr(_codegen, "_registers_source", lambda: True)


@contextmanager
def _unseen_by_coverage() -> Iterator[None]:
    """Keep a ``sys.monitoring`` coverage tool from seeing the code run inside.

    Coverage's ``sys.monitoring`` core holds on to every code object it sees start,
    for the rest of the session. A generated module run under it would never be
    collected, and its ``linecache`` entry would never go.
    """
    tool = sys.monitoring.COVERAGE_ID
    if sys.monitoring.get_tool(tool) is None:
        yield
        return

    events = sys.monitoring.get_events(tool)
    sys.monitoring.set_events(tool, 0)
    try:
        yield
    finally:
        sys.monitoring.set_events(tool, events)


def _generated(schema: Schema) -> Callable[..., Any]:
    """Return the generated validator a compiled schema runs."""
    compiled = schema.compile()._compiled
    assert compiled.__code__.co_filename.startswith("<probatio-generated-")
    return compiled


@pytest.mark.usefixtures("registering")
def test_traceback_shows_the_generated_line() -> None:
    """A traceback through generated code shows the generated source line."""
    schema = Schema({Required("a"): _explode}, compile=True)
    filename = _generated(schema).__code__.co_filename

    with pytest.raises(KeyError) as caught:
        schema({"a": 1})

    frames = traceback.extract_tb(caught.value.__traceback__)
    generated_frame = next(frame for frame in frames if frame.filename == filename)
    assert generated_frame.line == "out['a'] = _c0(_v)"


@pytest.mark.usefixtures("registering")
def test_getsource_reads_a_mapping_validator() -> None:
    """``inspect.getsource`` returns the generated source of a mapping validator."""
    source = inspect.getsource(_generated(Schema({"a": int, "b": str}, compile=True)))

    assert source.startswith("def _validate(data):\n")
    assert "isinstance(_v, _t0)" in source


@pytest.mark.usefixtures("registering")
def test_getsource_reads_a_sequence_validator() -> None:
    """``inspect.getsource`` returns the generated source of a sequence validator."""
    source = inspect.getsource(_generated(Schema([int], compile=True)))

    assert source.startswith("def _validate(data):\n")
    assert "for _v in _src0:" in source


@pytest.mark.usefixtures("registering")
def test_getsource_reads_a_dataclass_constructor() -> None:
    """``inspect.getsource`` returns the generated trusted dataclass constructor."""
    constructor = DataclassSchema(_Point)._fast_constructor()

    assert inspect.getsource(constructor) == (
        "def _construct(data):\n"
        "    return _Type(x=data['x'], y=(data['y'] if 'y' in data else _d1))\n"
    )


def test_same_shape_schemas_share_one_filename() -> None:
    """Two schemas of the same shape run the same cached code, under one filename."""
    first = _generated(Schema({"same_shape": int}, compile=True))
    second = _generated(Schema({"same_shape": str}, compile=True))

    assert first is not second
    assert first.__code__.co_filename == second.__code__.co_filename


@pytest.mark.usefixtures("registering")
def test_checkcache_keeps_a_live_entry() -> None:
    """``linecache.checkcache`` leaves a generated source in place."""
    filename = _generated(Schema({"kept": int}, compile=True)).__code__.co_filename

    linecache.checkcache()
    linecache.checkcache(filename)

    assert filename in linecache.cache
    assert linecache.getline(filename, 1) == "def _validate(data):\n"


@pytest.mark.usefixtures("registering")
def test_entry_outlives_the_cache_while_a_function_lives() -> None:
    """An evicted source stays registered while a function built from it runs."""
    validate = define_function("def _evicted(data):\n    return data", {}, "_evicted")
    filename = validate.__code__.co_filename
    _compile_source.cache_clear()
    gc.collect()

    assert filename in linecache.cache
    assert inspect.getsource(validate) == "def _evicted(data):\n    return data\n"


@pytest.mark.usefixtures("registering")
def test_entry_goes_once_the_function_and_the_cache_entry_are_gone() -> None:
    """The ``linecache`` entry is removed when nothing can run the source anymore."""
    with _unseen_by_coverage():
        validate = define_function(
            "def _dropped(data):\n    return data", {}, "_dropped"
        )
    filename = validate.__code__.co_filename
    del validate
    gc.collect()

    # The cache still holds the code, so the source is still reachable.
    assert filename in linecache.cache

    _compile_source.cache_clear()
    gc.collect()

    assert filename not in linecache.cache


@pytest.mark.usefixtures("registering")
def test_recompiling_after_eviction_uses_a_new_filename() -> None:
    """A source compiled again after eviction gets a fresh filename of its own."""
    source = "def _again(data):\n    return data"
    with _unseen_by_coverage():
        first = define_function(source, {}, "_again")
        _compile_source.cache_clear()
        second = define_function(source, {}, "_again")

    assert first.__code__.co_filename != second.__code__.co_filename

    # The old entry's finalizer must not take the new entry with it.
    old_filename = first.__code__.co_filename
    del first
    gc.collect()

    assert old_filename not in linecache.cache
    assert second.__code__.co_filename in linecache.cache


@pytest.mark.skipif(sys.flags.dev_mode, reason="the suite itself runs in dev mode")
def test_default_registers_nothing() -> None:
    """Outside development mode a generated source gets a filename and no lines."""
    validate = define_function("def _quiet(data):\n    return data", {}, "_quiet")
    filename = validate.__code__.co_filename

    assert filename.startswith("<probatio-generated-")
    assert filename not in linecache.cache
    with pytest.raises(OSError, match="could not get source code"):
        inspect.getsource(validate)


def test_dev_mode_registers_end_to_end() -> None:
    """``python -X dev`` really shows generated source, read through the doc's recipe."""
    script = (
        "import inspect\n"
        "from probatio import Schema\n"
        "schema = Schema({'a': int}, compile=True)\n"
        "print(inspect.getsource(schema.compile()._compiled).splitlines()[0])\n"
    )
    package_root = os.path.dirname(os.path.dirname(probatio.__file__))  # noqa: PTH120
    environment = {**os.environ, "PYTHONPATH": package_root}

    result = subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-X", "dev", "-c", script],
        capture_output=True,
        check=True,
        env=environment,
        text=True,
    )

    assert result.stdout == "def _validate(data):\n"
