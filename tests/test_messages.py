"""Tests for the English message catalog."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from string import Formatter

import pytest

import probatio
from probatio import (
    All,
    Any,
    Check,
    Invalid,
    Maybe,
    MultipleInvalid,
    Range,
    Schema,
    SomeOf,
)
from probatio._messages import CATALOG, render

_DOCS_TABLE = (
    Path(__file__).parent.parent
    / "docs"
    / "src"
    / "content"
    / "docs"
    / "reference"
    / "translation-keys.md"
)


def test_every_template_is_well_formed() -> None:
    """Every catalog template parses as a str.format template."""
    formatter = Formatter()
    for key, template in CATALOG.items():
        # parse() raises ValueError on a malformed template.
        assert list(formatter.parse(template)), key


def test_keys_are_snake_case() -> None:
    """Every translation key is a stable snake_case identifier."""
    for key in CATALOG:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", key), key


def test_render_formats_placeholders() -> None:
    """render interpolates placeholders into the template."""
    assert render("length_min", {"min": 10}) == "length of value must be at least 10"


def test_render_without_placeholders_returns_the_template() -> None:
    """render returns the bare template when there is nothing to interpolate."""
    assert render("required", None) == "required key not provided"


def test_docs_reference_mirrors_the_catalog() -> None:
    """The translation-keys reference page lists exactly the catalog, verbatim.

    The keys are public API; this pins the documentation to the source of
    truth, so adding, renaming, or rewording a key without updating the docs
    fails here instead of shipping drift.
    """
    documented: dict[str, str] = {}
    for line in _DOCS_TABLE.read_text().splitlines():
        # Tolerate prettier's column alignment padding around the cells.
        match = re.fullmatch(r"\| `([a-z0-9_]+)`\s*\| `(.*)`\s*\|", line)
        if match:
            documented[match.group(1)] = match.group(2).replace("\\|", "|")

    assert documented == CATALOG


def test_suggestion_suffix_renders_from_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The did-you-mean fragment comes from the catalog, so locales can swap it."""
    monkeypatch.setitem(CATALOG, "did_you_mean", ", bedoelde je {candidates}?")
    schema = Schema({"name": str})
    with pytest.raises(MultipleInvalid) as caught:
        schema({"nmae": "x"})
    error = caught.value.errors[0]
    assert error.error_message == "not a valid option, bedoelde je 'name'?"
    assert error.context["candidates"] == ["name"]


_SOURCE = Path(__file__).parent.parent / "src" / "probatio"

# The error classes the library exports, by name, to find where src builds one.
_ERROR_CLASSES = {
    name
    for name in dir(probatio)
    if isinstance(getattr(probatio, name), type)
    and issubclass(getattr(probatio, name), Invalid)
}


def test_every_error_the_library_builds_names_a_key() -> None:
    """Each place src constructs an error passes a translation key.

    ``MultipleInvalid`` only wraps other errors and reads its key from the first
    of them, so it is the one class left out. An error built through a variable
    (a ``clsoverride`` factory) is not seen here; those pass the key through.
    """
    missing = []
    for path in sorted(_SOURCE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name not in _ERROR_CLASSES or name == "MultipleInvalid":
                continue
            keywords = {keyword.arg for keyword in node.keywords}
            if "translation_key" not in keywords and None not in keywords:
                missing.append(f"{path.relative_to(_SOURCE)}:{node.lineno}")

    assert missing == []


def _first_error(schema: Schema, value: object) -> Invalid:
    """Validate and return the first error raised."""
    with pytest.raises(Invalid) as caught:
        schema(value)
    error = caught.value
    return error.errors[0] if isinstance(error, MultipleInvalid) else error


@pytest.mark.parametrize(
    ("validator", "value", "key"),
    [
        (All(int, Range(max=5), msg="small number"), 9, "range_max"),
        (All(int, msg="a number"), "x", "expected_type"),
        (Any(int, float, msg="a number"), "x", "expected_type"),
        (Any(Range(max=5), msg="small"), 9, "range_max"),
        (Maybe(int, msg="a number or nothing"), "x", "expected_type"),
    ],
    ids=["all-later-step", "all-first-step", "any-typed", "any-branch", "maybe"],
)
def test_a_custom_message_keeps_the_key_of_the_failure(
    validator: object, value: object, key: str
) -> None:
    """A wrapper given ``msg`` keeps the key its failing part's error carries."""
    error = _first_error(Schema(validator), value)
    assert error.translation_key == key
    assert str(error) == validator.msg  # type: ignore[attr-defined]


def test_some_of_keys_too_few_passes_and_keeps_the_joined_text() -> None:
    """Too few passes: the text joins the branch errors, the key names the count."""
    error = _first_error(Schema(SomeOf([int, str], min_valid=2)), 1.5)
    assert str(error) == "expected int, expected str"
    assert error.translation_key == "not_enough_valid"
    assert error.placeholders == {"passed": 0, "min": 2}


def test_some_of_keys_too_many_passes_with_failed_branches() -> None:
    """Too many passes beside a failed branch: joined text, the count's key."""
    error = _first_error(Schema(SomeOf([int, Range(min=0), str], max_valid=1)), 3)
    assert str(error) == "expected str"
    assert error.translation_key == "too_many_valid"
    assert error.placeholders == {"passed": 2, "max": 1}


def test_some_of_keeps_the_empty_text_when_every_branch_passed_too_few() -> None:
    """A ``min_valid`` above the branch count fails with voluptuous's empty text."""
    error = _first_error(Schema(SomeOf([int], min_valid=2)), 1)
    assert str(error) == ""
    assert error.translation_key == "not_enough_valid"
    assert error.placeholders == {"passed": 1, "min": 2}


def test_check_carries_the_generic_key() -> None:
    """A failed ``Check`` keeps its message and carries the generic key."""
    error = _first_error(Schema(Check(lambda value: value > 0, "must be positive")), -1)
    assert str(error) == "must be positive"
    assert error.translation_key == "not_a_valid_value"
