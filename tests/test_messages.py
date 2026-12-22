"""Tests for the English message catalog."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from string import Formatter
from typing import TYPE_CHECKING, NoReturn

import pytest

import probatio
from probatio import (
    All,
    Any,
    Check,
    Equal,
    In,
    Invalid,
    Maybe,
    MultipleInvalid,
    Range,
    Schema,
    SomeOf,
    Unique,
)
from probatio._messages import CATALOG, render, safe_repr, safe_str
from probatio.humanize import humanize_error

if TYPE_CHECKING:
    from collections.abc import Iterator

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


def test_render_quotes_a_duplicates_placeholder_that_is_not_a_plain_list() -> None:
    """A duplicates placeholder other than a plain list is quoted as one value."""

    class _RefusesIteration(list[int]):
        def __iter__(self) -> NoReturn:
            message = "no iterating"
            raise RuntimeError(message)

    rendered = render("contains_duplicate_items", {"items": _RefusesIteration([1, 1])})

    assert rendered == "contains duplicate items: [1, 1]"


def test_render_reads_a_long_list_item_through_list_itself() -> None:
    """A long list subclass quoted as one item is capped without its own methods."""

    class _RefusesReading(list[int]):
        def __iter__(self) -> NoReturn:
            message = "no iterating"
            raise RuntimeError(message)

        def __getitem__(self, index: object) -> NoReturn:
            message = "no indexing"
            raise RuntimeError(message)

        def __len__(self) -> int:
            return 0

    rendered = render(
        "element_not_valid", {"position": 0, "item": _RefusesReading(range(1000))}
    )

    assert "38, 39, ...] (960 more not shown)" in rendered
    assert "40," not in rendered


def test_render_quotes_an_object_that_only_claims_to_be_a_list() -> None:
    """An object spoofing ``list`` through ``__class__`` is quoted as one value."""

    class _ClaimsToBeList:
        __class__ = list  # type: ignore[assignment]

        def __repr__(self) -> str:
            return "a pretender"

    for key, placeholders in (
        ("element_not_valid", {"position": 0, "item": _ClaimsToBeList()}),
        ("contains_duplicate_items", {"items": _ClaimsToBeList()}),
        ("allowed_one_of", {"keys": _ClaimsToBeList()}),
    ):
        assert "a pretender" in render(key, placeholders), key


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


# Past Python's default limit of 4300 decimal digits, so str() and repr() refuse it.
_HUGE = 10**5000
_HUGE_HEX = hex(_HUGE)


@pytest.mark.parametrize(
    ("schema", "data", "shown"),
    [
        # The duplicate quotes the input, so its hex is capped like a path segment.
        pytest.param(
            Schema(Unique()), [_HUGE, _HUGE], f"[{_HUGE_HEX[:100]}", id="list"
        ),
        pytest.param(Schema(Range(max=_HUGE)), _HUGE * 10, _HUGE_HEX, id="bound"),
        pytest.param(Schema({int: str}), {_HUGE: 1}, f"[{_HUGE_HEX[:100]}", id="path"),
    ],
)
def test_an_integer_too_long_to_print_renders_in_hex(
    schema: Schema[object], data: object, shown: str
) -> None:
    """An error about an integer past the digit limit renders it in hex."""
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    error = caught.value

    assert shown in str(error)
    assert shown in humanize_error(data, error)
    # Neither of these may raise either; repr leaves the path out.
    repr(error)
    error.as_dict()


@pytest.mark.parametrize("key", [_HUGE, 10**1000], ids=["hex", "decimal"])
def test_an_integer_path_segment_is_capped(key: int) -> None:
    """A long integer key is capped in the rendered path like any segment."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema({int: str})({key: 1})
    rendered = str(caught.value)
    assert rendered.endswith("...]'")
    assert len(rendered) < 600


def test_humanize_shows_a_too_long_integer_in_hex() -> None:
    """humanize_error shows an offending integer past the digit limit in hex."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(str)(_HUGE)
    rendered = humanize_error(_HUGE, caught.value)
    # The value is capped at the usual length, like any long one.
    assert rendered.startswith(f"expected str. Got {_HUGE_HEX[:100]}")
    assert rendered.endswith("...")


@pytest.mark.parametrize(
    ("value", "rendered"),
    [
        pytest.param(_HUGE, _HUGE_HEX, id="int"),
        pytest.param([1, _HUGE], f"[1, {_HUGE_HEX}]", id="list"),
        pytest.param((_HUGE,), f"({_HUGE_HEX},)", id="tuple-of-one"),
        pytest.param((1, _HUGE), f"(1, {_HUGE_HEX})", id="tuple"),
        pytest.param({_HUGE: "a"}, f"{{{_HUGE_HEX}: 'a'}}", id="dict"),
        pytest.param({_HUGE}, "<set>", id="other-container"),
    ],
)
def test_safe_repr_writes_too_long_integers_in_hex(
    value: object, rendered: str
) -> None:
    """safe_repr rebuilds what repr refuses, with long integers in hex."""
    assert safe_repr(value) == rendered


def test_safe_repr_marks_a_container_holding_itself() -> None:
    """A refused container that holds itself renders the inner copy as ``...``."""
    loop: list[object] = [_HUGE]
    loop.append(loop)
    assert safe_repr(loop) == f"[{_HUGE_HEX}, ...]"


def test_safe_repr_gives_up_on_deep_nesting() -> None:
    """A huge integer nested thousands deep renders without a RecursionError."""
    nested: list[object] = [_HUGE]
    for _ in range(5000):
        nested = [nested]
    rendered = safe_repr(nested)
    assert rendered.startswith("[[[")
    assert "<list>" in rendered


class _TooDeep:
    """Stand in for a structure too deep for repr on this interpreter."""

    def __repr__(self) -> str:
        # How deep repr can go depends on the build (3.15 and free-threaded
        # builds guard the C stack, not a frame count), so raise directly.
        raise RecursionError


def test_safe_repr_names_a_value_too_deep_for_repr() -> None:
    """A value whose repr overflows the recursion limit renders as its type name."""
    assert safe_repr(_TooDeep()) == "<_TooDeep>"


class _ReprRefuses:
    """A value whose ``__repr__`` and ``__str__`` raise."""

    def __repr__(self) -> str:
        raise RuntimeError

    def __str__(self) -> str:
        raise RuntimeError


# One instance, so Unique sees the same item twice.
_DUPLICATE = _ReprRefuses()


class _Interrupts:
    """A value whose ``__repr__`` is interrupted from the keyboard."""

    def __repr__(self) -> str:
        raise KeyboardInterrupt


class _ListRefuses(list[int]):
    """A list whose ``__repr__`` and ``__iter__`` raise."""

    def __repr__(self) -> str:
        raise RuntimeError

    def __iter__(self) -> Iterator[int]:
        raise RuntimeError


class _TupleRefuses(tuple[int, ...]):
    """A tuple whose ``__repr__`` and ``__iter__`` raise."""

    __slots__ = ()

    def __repr__(self) -> str:
        raise RuntimeError

    def __iter__(self) -> Iterator[int]:
        raise RuntimeError


class _DictRefuses(dict[str, int]):
    """A dict whose ``__repr__`` and ``items`` raise."""

    def __repr__(self) -> str:
        raise RuntimeError

    def items(self) -> NoReturn:
        raise RuntimeError


@pytest.mark.parametrize(
    ("value", "rendered"),
    [
        pytest.param(_ReprRefuses(), "<_ReprRefuses>", id="object"),
        pytest.param([1, _ReprRefuses()], "[1, <_ReprRefuses>]", id="list"),
        pytest.param({"a": _ReprRefuses()}, "{'a': <_ReprRefuses>}", id="dict"),
        pytest.param(_ListRefuses([1]), "[1]", id="list-subclass"),
        pytest.param(_TupleRefuses((1,)), "(1,)", id="tuple-subclass"),
        pytest.param(_DictRefuses(a=1), "{'a': 1}", id="dict-subclass"),
    ],
)
def test_safe_repr_names_a_value_whose_repr_raises(
    value: object, rendered: str
) -> None:
    """A repr that raises renders as the type name, rebuilt inside a container."""
    assert safe_repr(value) == rendered


def test_safe_str_names_a_value_whose_str_raises() -> None:
    """A str that raises falls back to safe_repr and so to the type name."""
    assert safe_str(_ReprRefuses()) == "<_ReprRefuses>"


def test_safe_repr_lets_a_keyboard_interrupt_through() -> None:
    """Only ordinary exceptions are swallowed; KeyboardInterrupt propagates."""
    with pytest.raises(KeyboardInterrupt):
        safe_repr(_Interrupts())
    with pytest.raises(KeyboardInterrupt):
        render("value_not_equal", {"target": _Interrupts()})


@pytest.mark.parametrize(
    ("schema", "data", "message"),
    [
        pytest.param(
            Schema(Equal(_ReprRefuses())),
            1,
            "value is not equal to <_ReprRefuses>",
            id="equal",
        ),
        pytest.param(
            Schema(In([_ReprRefuses()])),
            1,
            "value must be one of [<_ReprRefuses>]",
            id="in",
        ),
        pytest.param(
            Schema(Unique()),
            [_DUPLICATE, _DUPLICATE],
            "contains duplicate items: [<_ReprRefuses>]",
            id="unique",
        ),
    ],
)
def test_a_placeholder_whose_repr_raises_renders_by_type_name(
    schema: Schema[object], data: object, message: str
) -> None:
    """An error quoting a value whose repr raises renders it by type name."""
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    error = caught.value

    assert str(error) == message
    assert error.msg == message
    assert error.error_message == message
    assert humanize_error(data, error).startswith(f"{message}. Got ")
    assert message in repr(error)
    assert error.as_dict()["errors"][0]["message"] == message


def test_safe_repr_and_str_pass_ordinary_values_through() -> None:
    """Values that print normally render exactly as repr and str would."""
    assert safe_repr("a") == "'a'"
    assert safe_str("a") == "a"
    assert safe_str(_HUGE) == _HUGE_HEX


def test_a_repr_placeholder_too_long_to_print_renders_in_hex() -> None:
    """A ``{name!r}`` placeholder holding a too-long integer renders in hex."""
    assert render("write_once_already_set", {"field": _HUGE}) == (
        f"{_HUGE_HEX} is write-once and already set"
    )


def test_a_long_list_placeholder_with_a_huge_integer_is_capped_and_safe() -> None:
    """A capped list placeholder writes a too-long integer in hex."""
    rendered = render("contains_duplicate_items", {"items": [_HUGE, *range(50)]})
    assert rendered.startswith(f"contains duplicate items: [{_HUGE_HEX[:497]}..., 0, 1")
    assert rendered.endswith("(11 more not shown)")
