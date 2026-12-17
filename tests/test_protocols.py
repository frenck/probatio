"""Tests for the hooks in ``probatio._protocols`` and ``child_schemas``."""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import textwrap
from typing import Any as TypingAny

import pytest

import probatio
import probatio.validators
from probatio import (
    All,
    Any,
    EnsureList,
    ExactSequence,
    FromJSONString,
    Maybe,
    Msg,
    Range,
    Schema,
    SomeOf,
    TaggedUnion,
    Union,
    Unordered,
)
from probatio._protocols import child_schemas
from probatio.codecs.jsonschema import _decode, _encode, _nodes

# Building one of these inside a class body is what holding a sub-schema means.
# ``_compile_validators`` is the combinators' shared wrapper around ``compile_schema``.
_COMPILERS = frozenset(
    {"Schema", "compile_schema", "compile_node", "_compile_validators"}
)

# The validators known to hold sub-schemas, so the scan below cannot pass by
# finding nothing: the public ones, and the JSON Schema decoder's own wrappers.
_KNOWN_HOLDERS = {
    All,
    Any,
    Union,
    SomeOf,
    ExactSequence,
    Unordered,
    Maybe,
    Msg,
    EnsureList,
    _nodes._Not,
    _nodes._WhenType,
    _nodes._ContainsCount,
    _nodes._JsonPrefixItems,
}

# Holders that do not define the hook, on purpose. ``FromJSONString`` compiles its
# inner schema but keeps no raw copy, and giving it one changes how a ``Self``
# inside resolves: reached through a combinator it would start to bind, reached
# directly it would not. That is a behavior change of its own.
_WITHOUT_HOOK = {FromJSONString}


def _probatio_classes() -> set[type]:
    """Every class the public API exports, the validators define, or the decoder builds."""
    classes = {
        value
        for name in probatio.__all__
        if inspect.isclass(value := getattr(probatio, name))
    }
    modules = [
        importlib.import_module(f"probatio.validators.{module_info.name}")
        for module_info in pkgutil.iter_modules(probatio.validators.__path__)
    ]
    for module in [*modules, _nodes, _encode, _decode]:
        classes.update(
            value
            for value in vars(module).values()
            if inspect.isclass(value) and value.__module__ == module.__name__
        )
    return classes


def _compiles_a_sub_schema(cls: type) -> bool:
    """Whether the class body itself builds a ``Schema`` or compiles a schema node."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name in _COMPILERS:
            return True
    return False


def _holders() -> set[type]:
    """The Probatio classes that compile sub-schemas, a ``Schema`` itself excepted.

    A ``Schema`` (and its dataclass and TypedDict subclasses) is a compile boundary
    that resolves its own ``Self``, so it is not a node with children.
    """
    return {
        cls
        for cls in _probatio_classes()
        if not issubclass(cls, Schema) and _compiles_a_sub_schema(cls)
    }


def test_the_holder_scan_finds_the_known_holders() -> None:
    """The source scan picks up every validator known to hold sub-schemas."""
    assert _holders() >= _KNOWN_HOLDERS


def test_every_holder_exposes_its_child_schemas() -> None:
    """Every Probatio class that compiles a sub-schema defines the children hook."""
    missing = sorted(
        cls.__qualname__
        for cls in _holders() - _WITHOUT_HOOK
        if not hasattr(cls, "__probatio_child_schemas__")
    )
    assert missing == []


@pytest.mark.parametrize("cls", sorted(_WITHOUT_HOOK, key=lambda cls: cls.__name__))
def test_an_exempt_holder_is_still_a_holder_without_the_hook(cls: type) -> None:
    """An exemption is dropped once the class gains the hook or stops holding."""
    assert cls in _holders()
    assert not hasattr(cls, "__probatio_child_schemas__")


# A validator instance compares by identity, so the cases share this one.
_AT_LEAST_ZERO = Range(min=0)


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        (All(int, _AT_LEAST_ZERO), (int, _AT_LEAST_ZERO)),
        (Any(int, str), (int, str)),
        (Union(int, {"a": int}), (int, {"a": int})),
        (SomeOf([int, str], min_valid=1), (int, str)),
        (ExactSequence([int, str]), (int, str)),
        (Unordered([int, str]), (int, str)),
        (Maybe(int), (int,)),
        (Msg(int, "not an int"), (int,)),
        (EnsureList(int), (int,)),
    ],
)
def test_child_schemas_returns_the_raw_children(
    node: TypingAny, expected: tuple[TypingAny, ...]
) -> None:
    """A holder hands back the raw schemas it was given, in order."""
    assert child_schemas(node) == expected


def test_child_schemas_of_a_tagged_union_lists_cases_then_default() -> None:
    """A TaggedUnion's children are its case schemas, then its default."""
    grid = {"type": "grid"}
    solar = {"type": "solar"}
    fallback = {"type": str}
    node = TaggedUnion("type", {"grid": grid, "solar": solar}, default=fallback)
    assert child_schemas(node) == (grid, solar, fallback)


@pytest.mark.parametrize(
    "node",
    [
        Range(min=0),
        EnsureList(),
        len,
        int,
        All,
        {"a": int},
        [int],
        None,
    ],
)
def test_child_schemas_of_a_node_without_children_is_empty(node: TypingAny) -> None:
    """A leaf, a type, a validator class, a container, or a literal has no children."""
    assert child_schemas(node) == ()
