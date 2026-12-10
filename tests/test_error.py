"""Tests for the probatio error hierarchy."""

from __future__ import annotations

import copy
import gc
import pickle
import weakref
from difflib import get_close_matches
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

import probatio
from probatio import Coerce, ExactSequence, In, Required, Schema, _messages
from probatio import error as error_module
from probatio.error import (
    _NO_SUGGESTION,
    _SUGGESTION_MAX_HINTED,
    _SUGGESTION_MAX_LENGTH,
    _SUGGESTION_MAX_POOL,
    CoerceInvalid,
    Error,
    ExtraKeysInvalid,
    InInvalid,
    Invalid,
    MultipleInvalid,
    RangeInvalid,
    TypeInvalid,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def test_invalid_defaults() -> None:
    """A bare Invalid has an empty path and echoes its message."""
    err = Invalid("not a number")
    assert err.msg == "not a number"
    assert err.path == []
    assert err.error_message == "not a number"
    assert err.error_type is None
    assert str(err) == "not a number"


def test_invalid_renders_path() -> None:
    """The path is appended as a dotted trail, the message stays bare."""
    err = Invalid("expected int", path=["config", "port"])
    assert err.path == ["config", "port"]
    assert err.error_message == "expected int"
    assert str(err) == "expected int at 'config.port'"


def test_invalid_renders_deep_path_with_indices() -> None:
    """Sequence indices render as [n] inside the dotted trail."""
    err = Invalid(
        "expected str",
        path=["automation", 0, "triggers", 2, "entity_id"],
    )
    assert str(err) == "expected str at 'automation[0].triggers[2].entity_id'"


def test_invalid_renders_index_first_path_segment() -> None:
    """A path starting at a sequence index renders without a leading dot."""
    err = Invalid("expected str", path=[1, "name"])
    assert str(err) == "expected str at '[1].name'"


def test_invalid_renders_hyphenated_key_bare() -> None:
    """A hyphenated key (common in configuration) renders without brackets."""
    err = Invalid("expected int", path=["scan-interval"])
    assert str(err) == "expected int at 'scan-interval'"


def test_invalid_renders_awkward_key_bracketed() -> None:
    """A key that does not read cleanly bare falls back to a bracketed repr."""
    err = Invalid("expected int", path=["server", "my key"])
    assert str(err) == "expected int at 'server['my key']'"


def test_invalid_renders_angle_bracket_key_with_control_chars_bracketed() -> None:
    """An attacker-shaped <...> key falls back to repr; no raw control characters."""
    err = Invalid("bad", path=["<bad\nkey>"])
    assert str(err) == "bad at '['<bad\\nkey>']'"
    assert "\n" not in str(err)


def test_invalid_renders_group_segment_bare() -> None:
    """An identifier-like <group> segment renders bare, keeping its brackets."""
    err = Invalid("bad", path=["server", "<auth>"])
    assert str(err) == "bad at 'server.<auth>'"


def test_invalid_renders_bool_key_bracketed() -> None:
    """A boolean key renders as its repr, not as a sequence index."""
    err = Invalid("expected int", path=[True])
    assert str(err) == "expected int at '[True]'"


class _ReprRefuses:
    """A hashable key whose ``__repr__`` raises."""

    def __repr__(self) -> str:
        raise RuntimeError


class _StrRefuses(str):
    """A ``str`` subclass whose ``__str__`` and ``__repr__`` raise."""

    __slots__ = ()

    def __str__(self) -> str:
        raise RuntimeError

    def __repr__(self) -> str:
        raise RuntimeError


def test_invalid_renders_a_key_whose_repr_raises_by_type_name() -> None:
    """A path key whose repr raises renders as its type name in brackets."""
    err = Invalid("bad", path=["server", _ReprRefuses()])
    assert str(err) == "bad at 'server[<_ReprRefuses>]'"


@pytest.mark.parametrize("text", ["xy", "x y"], ids=["bare", "bracketed"])
def test_invalid_renders_a_str_key_whose_str_raises_by_type_name(text: str) -> None:
    """A str subclass key whose str and repr raise renders bracketed, not as a group."""
    err = Invalid("bad", path=[_StrRefuses(text)])
    assert str(err) == "bad at '[<_StrRefuses>]'"
    assert error_module.render_path(err.path) == "[<_StrRefuses>]"


class _IntRefuses(int):
    """An ``int`` subclass whose ``__format__``, ``__str__`` and ``__repr__`` raise."""

    __slots__ = ()

    def __format__(self, spec: str) -> str:
        raise RuntimeError

    def __str__(self) -> str:
        raise RuntimeError

    def __repr__(self) -> str:
        raise RuntimeError


def test_invalid_renders_an_int_key_that_refuses_by_its_plain_value() -> None:
    """An int subclass key that refuses to render shows the integer it holds."""
    err = Invalid("bad", path=["items", _IntRefuses(5)])
    assert str(err) == "bad at 'items[5]'"


def test_invalid_does_not_render_error_type() -> None:
    """The error type attribute is kept, but no longer rendered (ADR-015)."""
    err = Invalid("nope", error_type="dictionary value")
    assert err.error_type == "dictionary value"
    assert str(err) == "nope"


def test_invalid_error_message_is_independent_of_message() -> None:
    """error_message can differ from the human message (and stays bare)."""
    err = Invalid("display", error_message="required key not provided", path=["x"])
    assert err.error_message == "required key not provided"


def test_prepend_adds_segments_to_the_front() -> None:
    """prepend grows the path from the front as an error bubbles up."""
    err = Invalid("bad", path=["port"])
    err.prepend(["targets", "localhost"])
    assert err.path == ["targets", "localhost", "port"]


def test_subclasses_are_invalid() -> None:
    """Semantic subclasses are catchable as Invalid (and as Error)."""
    err = TypeInvalid("expected int")
    assert isinstance(err, Invalid)
    assert isinstance(err, Error)


def test_multiple_invalid_collects_errors() -> None:
    """MultipleInvalid holds a list and delegates to the first error."""
    first = Invalid("first", path=["a"], error_type="value")
    second = Invalid("second", path=["b"])
    multi = MultipleInvalid([first, second])

    assert multi.errors == [first, second]
    assert multi.msg == "first"
    assert multi.path == ["a"]
    assert multi.error_message == "first"
    assert multi.error_type == "value"
    assert str(multi) == str(first)

    multi.error_type = "dictionary value"

    assert first.error_type == "dictionary value"


def test_multiple_invalid_add_and_prepend() -> None:
    """add appends, prepend propagates to every wrapped error."""
    multi = MultipleInvalid([Invalid("one", path=["a"])])

    multi.add(Invalid("two", path=["b"]))
    multi.prepend(["root"])

    assert [e.path for e in multi.errors] == [["root", "a"], ["root", "b"]]


def test_empty_multiple_invalid_is_not_a_half_valid_state() -> None:
    """An empty MultipleInvalid (built incrementally) reads safely, never IndexError."""
    multi = MultipleInvalid()
    assert multi.errors == []
    assert multi.msg == ""
    assert multi.path == []
    assert multi.error_message == ""
    assert multi.error_type is None
    assert multi.code is None
    assert multi.context == {}
    assert multi.translation_key is None
    assert multi.placeholders == {}
    assert str(multi) == "no validation errors"
    multi.error_type = "ignored while empty"  # no-op, must not raise
    assert multi.error_type is None

    # And once populated incrementally it behaves normally.
    multi.add(Invalid("boom", path=["x"]))
    assert multi.msg == "boom"
    assert multi.path == ["x"]


def test_multiple_invalid_repr_lists_errors() -> None:
    """The repr surfaces the wrapped errors for debugging."""
    multi = MultipleInvalid([Invalid("boom")])
    assert "MultipleInvalid(" in repr(multi)


def test_subclasses_carry_a_default_code() -> None:
    """Each semantic subclass has a stable machine-readable code."""
    assert TypeInvalid("x").code == "type"
    assert RangeInvalid("x").code == "range"
    assert Invalid("x").code is None


def test_explicit_code_overrides_the_default() -> None:
    """An explicit code wins over the class default."""
    assert TypeInvalid("x", code="custom").code == "custom"


def test_structured_fields_default_empty() -> None:
    """Context and placeholders default to empty, translation_key to None."""
    err = Invalid("x")
    assert err.context == {}
    assert err.placeholders == {}
    assert err.translation_key is None


def test_structured_fields_can_be_set() -> None:
    """The structured layer can be populated at construction."""
    err = Invalid(
        "bad",
        code="too_small",
        context={"min": 0},
        translation_key="value_too_small",
        placeholders={"min": "0"},
    )
    assert err.code == "too_small"
    assert err.context == {"min": 0}
    assert err.translation_key == "value_too_small"
    assert err.placeholders == {"min": "0"}


def test_as_dict_shape() -> None:
    """as_dict renders the structured layer for machine handling."""
    err = TypeInvalid("expected int", path=["port"], context={"expected": "int"})
    rendered = err.as_dict()
    assert rendered == {
        "code": "type",
        "message": "expected int",
        "path": ["port"],
        "secret": False,
        "context": {"expected": "int"},
        "translation_key": None,
        "placeholders": {},
    }


def test_multiple_invalid_as_dict_wraps_children() -> None:
    """MultipleInvalid.as_dict lists each child error's structured form."""
    multi = MultipleInvalid([TypeInvalid("expected int", path=["a"])])
    rendered = multi.as_dict()
    assert rendered["errors"][0]["code"] == "type"


def test_multiple_invalid_delegates_the_secret_flag() -> None:
    """MultipleInvalid reads the first error's redaction flag and writes every one."""
    first = TypeInvalid("boom", path=["pw"])
    second = RangeInvalid("too big: 42", path=["pw"])
    nested_leaf = TypeInvalid("deep: 42", path=["pw", "inner"])
    multi = MultipleInvalid([first, second, MultipleInvalid([nested_leaf])])
    multi.__cause__ = ValueError("cause: 42")
    multi.add_note("note: 42")
    first.add_note("note: 42")
    assert multi.secret is False
    multi.secret = True
    assert first.secret is True
    assert second.secret is True
    assert nested_leaf.secret is True
    assert multi.secret is True
    assert "42" not in repr(multi)
    assert multi.__cause__ is None
    assert multi.__suppress_context__ is True
    assert not hasattr(multi, "__notes__")
    assert not hasattr(first, "__notes__")
    # Clearing the flag reaches every error too, and redacts nothing.
    multi.secret = False
    assert not any(error.secret for error in (first, second, nested_leaf))
    # An empty collection reports no secret and swallows a write.
    empty = MultipleInvalid([])
    assert empty.secret is False
    empty.secret = True
    assert empty.secret is False


def test_multiple_invalid_secret_rebinds_args() -> None:
    """Marking a collection secret stops args holding the list it was built from."""
    source = [TypeInvalid("boom", path=["pw"])]
    multi = MultipleInvalid(source)
    source.append(TypeInvalid("leaked: s3cr3t", path=["pw"]))

    multi.secret = True

    assert multi.args == (multi.errors,)
    assert b"s3cr3t" not in pickle.dumps(multi)


def test_setting_secret_scrubs_the_error() -> None:
    """Marking an error secret scrubs every surface that can quote the value."""
    err = RangeInvalid(
        "value must be at most 10, got 's3cr3t'",
        path=["pw"],
        error_message="got 's3cr3t'",
        error_type="dictionary value",
        code="custom",
        context={"value": "s3cr3t"},
        translation_key="range_max",
        placeholders={"value": "s3cr3t"},
    )
    err.__cause__ = ValueError("invalid literal for int(): 's3cr3t'")
    err.__context__ = err.__cause__
    err.add_note("rejected credential: s3cr3t")

    err.secret = True

    assert not hasattr(err, "__notes__")

    assert err.secret is True
    for surface in (
        str(err),
        repr(err),
        err.msg,
        err.error_message,
        repr(err.args),
        repr(err.as_dict()),
        repr(pickle.loads(pickle.dumps(err))),  # noqa: S301
    ):
        assert "s3cr3t" not in surface
    assert err.msg == "not a valid value"
    assert str(err) == "not a valid value at 'pw'"
    assert err.translation_key == "not_a_valid_value"
    assert err.placeholders == {}
    assert err.context == {}
    assert err.args == ("not a valid value",)
    assert err.__cause__ is None
    assert err.__context__ is None
    assert err.__suppress_context__ is True
    # What does not depend on the value stays.
    assert err.code == "custom"
    assert err.path == ["pw"]
    assert err.error_type == "dictionary value"


def test_redacted_error_keeps_one_args_entry() -> None:
    """A scrubbed error defers its message but never has empty args (CodSpeed)."""
    err = TypeInvalid("expected int, got 's3cr3t'")
    err.secret = True
    assert err.args == (None,)
    assert err.msg == "not a valid value"


def test_redacted_error_pickles_without_the_value() -> None:
    """A redacted error round-trips through pickle still scrubbed."""
    err = InInvalid(
        path=["pw"],
        suggest_value="alphq",
        suggest_pool=["alpha", "beta"],
        translation_key="value_one_of",
        placeholders={"values": ["alpha", "beta"]},
    )
    err.secret = True
    restored = pickle.loads(pickle.dumps(err))  # noqa: S301
    assert restored.msg == "not a valid value"
    assert restored.candidates == []
    assert restored.context == {}
    assert restored.secret is True


def test_unsetting_secret_does_not_restore_the_message() -> None:
    """Redaction is one-way: clearing the flag keeps the scrubbed message."""
    err = TypeInvalid("expected int, got 's3cr3t'", path=["pw"])
    err.secret = True
    err.secret = False
    assert err.secret is False
    assert err.msg == "not a valid value"


def test_redaction_drops_a_suggestion_read_before_it() -> None:
    """A hint already matched and cached is dropped when the error is redacted."""
    err = InInvalid(
        path=["pw"],
        suggest_value="alphq",
        suggest_pool=["alpha", "beta"],
        translation_key="value_one_of",
        placeholders={"values": ["alpha", "beta"]},
    )
    assert err.candidates == ["alpha"]
    assert "did you mean" in str(err)
    assert err.context == {"candidates": ["alpha"]}

    err.secret = True

    assert err.candidates == []
    assert err.context == {}
    assert str(err) == "not a valid value at 'pw'"
    assert "alpha" not in repr(err.as_dict())


def test_redaction_settles_a_suggestion_never_read() -> None:
    """An unread hint is never matched once the error is redacted."""
    err = ExtraKeysInvalid(
        path=["pw"],
        suggest_value="alphq",
        suggest_pool=("alpha",),
        translation_key="not_a_valid_option",
    )
    err.secret = True
    assert err._suggest_value is _NO_SUGGESTION
    assert err.candidates == []
    assert err.error_message == "not a valid value"


def test_multiple_invalid_delegates_structured_fields() -> None:
    """MultipleInvalid surfaces the first error's structured fields."""
    first = TypeInvalid(
        "boom",
        code="type",
        context={"expected": "int"},
        translation_key="key",
        placeholders={"x": "1"},
    )
    multi = MultipleInvalid([first])
    assert multi.code == "type"
    assert multi.context == {"expected": "int"}
    assert multi.translation_key == "key"
    assert multi.placeholders == {"x": "1"}


def test_engine_attaches_codes_and_context() -> None:
    """The engine produces coded errors: extra keys and type mismatches."""
    schema = probatio.Schema({"port": int})

    with pytest.raises(probatio.MultipleInvalid) as caught:
        schema({"port": "x", "extra": 1})

    by_code = {error.code: error for error in caught.value.errors}
    assert "type" in by_code
    assert by_code["type"].context == {"expected": "int"}
    assert "extra_keys_not_allowed" in by_code


def test_errors_are_exported_at_top_level() -> None:
    """The public error names are reachable from the package root."""
    assert probatio.Invalid is Invalid
    assert issubclass(probatio.MultipleInvalid, probatio.Invalid)


def test_long_path_segment_is_truncated_in_str() -> None:
    """A huge path segment cannot blow up the rendered error string."""
    huge = "k" * 5000
    err = Invalid("bad", path=[huge])
    rendered = str(err)
    assert rendered.endswith("...]'")
    assert len(rendered) < 600


def test_normal_path_segment_is_not_truncated() -> None:
    """An ordinary key renders in full, with no truncation."""
    err = Invalid("bad", path=["port"])
    assert str(err) == "bad at 'port'"


def test_deferred_message_renders_from_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no message and a translation_key, the text renders from the catalog."""
    monkeypatch.setitem(_messages.CATALOG, "test_min", "value must be at least {min}")
    err = Invalid(translation_key="test_min", placeholders={"min": 10}, path=["n"])
    assert err.msg == "value must be at least 10"
    assert err.error_message == "value must be at least 10"
    assert str(err) == "value must be at least 10 at 'n'"
    assert err.translation_key == "test_min"
    assert err.placeholders == {"min": 10}


def test_deferred_message_is_rendered_once_and_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first read renders and caches; later catalog changes do not show."""
    monkeypatch.setitem(_messages.CATALOG, "test_key", "first")
    err = Invalid(translation_key="test_key")
    assert err.msg == "first"
    monkeypatch.setitem(_messages.CATALOG, "test_key", "second")
    assert err.msg == "first"
    assert err.args == ("first",)


def test_deferred_message_without_placeholders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A template with no placeholders renders as-is."""
    monkeypatch.setitem(_messages.CATALOG, "test_plain", "value is not allowed")
    err = Invalid(translation_key="test_plain")
    assert err.error_message == "value is not allowed"


def test_explicit_message_wins_over_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom message keeps its text; the key still rides along."""
    monkeypatch.setitem(_messages.CATALOG, "test_min", "value must be at least {min}")
    err = Invalid(
        "own words",
        translation_key="test_min",
        placeholders={"min": 10},
    )
    assert err.msg == "own words"
    assert err.error_message == "own words"
    assert err.translation_key == "test_min"


def test_deferred_message_repr_renders_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """repr of a deferred error shows the rendered message, not the sentinel."""
    monkeypatch.setitem(_messages.CATALOG, "test_plain", "value is not allowed")
    err = Invalid(translation_key="test_plain")
    assert repr(err) == "Invalid('value is not allowed')"


def test_invalid_without_message_or_key_is_empty() -> None:
    """Neither a message nor a key renders as an empty message."""
    err = Invalid()
    assert err.msg == ""
    assert str(err) == ""


class _Field(StrEnum):
    """Keys and members as a ``StrEnum``, like an integration's action fields."""

    GREEN = "green"
    ORANGE = "orange"


class _LegacyField(str, Enum):  # noqa: UP042 - the pre-StrEnum spelling, on purpose
    """Keys and members as a ``(str, Enum)`` mixin, whose ``str()`` is the name."""

    GREEN = "green"
    ORANGE = "orange"


@pytest.mark.parametrize("field", [_Field, _LegacyField])
def test_unknown_key_suggests_a_str_enum_key_by_value(
    field: type[_Field | _LegacyField],
) -> None:
    """A near-miss of a string enum key suggests it by value, not by repr."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema({Required(field.GREEN): str})({"gren": "x"})
    error = caught.value.errors[0]
    assert error.error_message == "not a valid option, did you mean 'green'?"
    assert all(type(candidate) is str for candidate in error.candidates)


@pytest.mark.parametrize("field", [_Field, _LegacyField])
def test_in_suggests_a_str_enum_member_by_value(
    field: type[_Field | _LegacyField],
) -> None:
    """A near-miss of a string enum member in In suggests it by value, not by repr."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(In([field.GREEN, field.ORANGE]))("gren")
    error = caught.value.errors[0]
    assert error.error_message.endswith(", did you mean 'green'?")
    assert all(type(candidate) is str for candidate in error.candidates)


@pytest.mark.parametrize(
    ("spec", "data"),
    [
        ({"a": int, "b": int}, {"a": "x", "b": "y"}),
        ([int], ["x", "y"]),
        (ExactSequence([int, int]), ["x", "y"]),
    ],
    ids=["mapping", "sequence", "exact sequence"],
)
def test_engine_raised_multiple_invalid_keeps_its_errors_in_args(
    spec: object, data: object
) -> None:
    """Rebuilding the exception from ``args`` gives back the same child errors."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(spec)(data)

    error = caught.value
    assert len(error.errors) == 2
    assert type(error)(*error.args).errors == error.errors


# The "did you mean ...?" hint matches untrusted input, so it is bounded: by the
# value's length, the pool's size, and how many errors of one validation get one.


def _in_miss(container: list[str], value: object) -> InInvalid:
    """Return the error ``In(container)`` raises for ``value``."""
    with pytest.raises(InInvalid) as caught:
        In(container)(value)
    return caught.value


@pytest.mark.parametrize(
    ("length", "hinted"),
    [
        (_SUGGESTION_MAX_LENGTH - 1, True),
        (_SUGGESTION_MAX_LENGTH, True),
        (_SUGGESTION_MAX_LENGTH + 1, False),
    ],
    ids=["under", "at", "over"],
)
def test_hint_value_length_cap(length: int, hinted: bool) -> None:  # noqa: FBT001
    """A value is hinted up to the length cap, and not one character past it."""
    option = "k" * length
    error = _in_miss([option], "k" * (length - 1) + "z")
    assert error.candidates == ([option] if hinted else [])
    assert ("did you mean" in error.msg) is hinted


@pytest.mark.parametrize(
    ("length", "hinted"),
    [(_SUGGESTION_MAX_LENGTH, True), (_SUGGESTION_MAX_LENGTH + 1, False)],
    ids=["at", "over"],
)
def test_unknown_key_length_cap(length: int, hinted: bool) -> None:  # noqa: FBT001
    """An unknown key is hinted up to the length cap, and not past it."""
    known = "k" * length
    with pytest.raises(MultipleInvalid) as caught:
        Schema({known: int})({"k" * (length - 1) + "z": 1})
    assert caught.value.errors[0].candidates == ([known] if hinted else [])


@pytest.mark.parametrize(
    ("size", "hinted"),
    [
        (_SUGGESTION_MAX_POOL - 1, True),
        (_SUGGESTION_MAX_POOL, True),
        (_SUGGESTION_MAX_POOL + 1, False),
    ],
    ids=["under", "at", "over"],
)
def test_hint_pool_size_cap(size: int, hinted: bool) -> None:  # noqa: FBT001
    """A pool is matched up to the size cap, and not one entry past it."""
    options = [f"option_{index:04d}" for index in range(size)]
    error = _in_miss(options, "option_0001x")
    assert bool(error.candidates) is hinted


def test_hint_past_a_cap_is_otherwise_the_same_error() -> None:
    """Past a cap the error matches a no-match error in everything it exposes."""
    capped = _in_miss(["name"], "n" * (_SUGGESTION_MAX_LENGTH + 1))
    unmatched = _in_miss(["name"], "zzzz")
    assert type(capped) is type(unmatched)
    assert capped.as_dict() == unmatched.as_dict()
    assert capped.candidates == unmatched.candidates == []
    assert "candidates" not in capped.context


def _hinted(error: MultipleInvalid) -> list[Invalid]:
    """Return the child errors that carry a hint."""
    return [child for child in error.errors if getattr(child, "candidates", None)]


@pytest.mark.parametrize(
    ("unknown", "hinted"),
    [
        (_SUGGESTION_MAX_HINTED - 1, _SUGGESTION_MAX_HINTED - 1),
        (_SUGGESTION_MAX_HINTED, _SUGGESTION_MAX_HINTED),
        (_SUGGESTION_MAX_HINTED + 1, _SUGGESTION_MAX_HINTED),
        (1000, _SUGGESTION_MAX_HINTED),
    ],
    ids=["under", "at", "over", "many"],
)
def test_hints_per_validation_cap(unknown: int, hinted: int) -> None:
    """At most the cap's worth of unknown keys in one mapping get a hint."""
    known = {f"field_{index:04d}": int for index in range(unknown)}
    with pytest.raises(MultipleInvalid) as caught:
        Schema(known)({f"{name}x": 1 for name in known})
    assert len(caught.value.errors) == unknown
    assert len(_hinted(caught.value)) == hinted


def test_hints_cap_keeps_the_first_errors_in_order() -> None:
    """The hinted errors are the first ones, in the order the input has them."""
    known = {f"field_{index:04d}": int for index in range(30)}
    with pytest.raises(MultipleInvalid) as caught:
        Schema(known)({f"{name}x": 1 for name in known})
    hinted = _hinted(caught.value)
    assert hinted == caught.value.errors[:_SUGGESTION_MAX_HINTED]


@pytest.mark.parametrize(
    ("spec", "data"),
    [
        (
            [{"field_0000": int, "field_0001": int}],
            [{"field_0000x": 1} for _ in range(50)],
        ),
        ([In(["field_0000", "field_0001"])], ["field_0000x"] * 50),
    ],
    ids=["mappings in a list", "In in a list"],
)
def test_hints_cap_spans_the_whole_validation(spec: object, data: object) -> None:
    """The cap counts across nested collections, not per mapping."""
    with pytest.raises(MultipleInvalid) as caught:
        Schema(spec)(data)
    assert len(caught.value.errors) == 50
    assert len(_hinted(caught.value)) == _SUGGESTION_MAX_HINTED


def test_hint_past_the_count_cap_is_otherwise_the_same_error() -> None:
    """An unhinted error past the cap matches a no-match one, path aside."""
    known = {f"field_{index:04d}": int for index in range(30)}
    data = {f"{name}x": 1 for name in known}
    with pytest.raises(MultipleInvalid) as caught:
        Schema(known)({**data, "zzzzzzzzzzzz": 1})
    past_cap = caught.value.errors[_SUGGESTION_MAX_HINTED].as_dict()
    unmatched = caught.value.errors[-1].as_dict()
    assert past_cap.pop("path") != unmatched.pop("path")
    assert past_cap == unmatched


def test_hints_cap_bounds_the_matching_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rendering every error of a huge payload runs the matcher at most cap times."""
    calls = 0
    real = error_module.get_close_matches

    def counting(*args: Any, **kwargs: Any) -> list[str]:
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(error_module, "get_close_matches", counting)

    known = {f"field_{index:04d}": int for index in range(50)}
    with pytest.raises(MultipleInvalid) as caught:
        Schema(known)({f"key_{index}": 1 for index in range(5000)})
    for child in caught.value.errors:
        _ = child.msg
    assert calls == _SUGGESTION_MAX_HINTED


def test_hints_cap_keeps_and_counts_an_already_read_hint() -> None:
    """A hint read before collection stays and counts; errors with none do not."""
    errors: list[Invalid] = [
        InInvalid(suggest_value="nmae", suggest_pool=["name"])
        for _ in range(_SUGGESTION_MAX_HINTED + 5)
    ]
    assert errors[0].candidates == ["name"]
    # Read past the cap too: what a reader has already seen is never taken back.
    assert errors[-1].candidates == ["name"]
    unhintable = InInvalid(suggest_value=1, suggest_pool=["name"])
    unmatched = InInvalid(suggest_value="zzzz", suggest_pool=["name"])
    assert unmatched.candidates == []

    collected = MultipleInvalid([TypeInvalid(), unhintable, unmatched, *errors])

    assert _hinted(collected) == [*errors[:_SUGGESTION_MAX_HINTED], errors[-1]]


class _Trap(str):
    """A ``str`` subclass that hashes and compares like ``str``, and records any
    other method of its own the hint calls (each one raises)."""

    __slots__ = ()

    calls: ClassVar[list[str]] = []

    __hash__ = str.__hash__
    __eq__ = str.__eq__

    def _trap(self, name: str) -> Any:
        """Record the call and raise, so a leaked call cannot go unnoticed."""
        _Trap.calls.append(name)
        raise RuntimeError(name)

    def __ne__(self, other: object) -> bool:
        """Trap inequality, which an exclusion filter would reach for."""
        return self._trap("__ne__")

    def __iter__(self) -> Any:
        """Trap iteration, which difflib would reach for."""
        return self._trap("__iter__")

    def __len__(self) -> int:
        """Trap the length, which a length check would reach for."""
        return self._trap("__len__")

    def __getitem__(self, item: Any) -> Any:
        """Trap indexing."""
        return self._trap("__getitem__")

    def __str__(self) -> str:
        """Trap ``str()``."""
        return self._trap("__str__")

    def __repr__(self) -> str:
        """Trap ``repr()``."""
        return self._trap("__repr__")

    def lower(self) -> str:
        """Trap ``lower``."""
        return self._trap("lower")


class _Hostile(str):
    """A ``str`` subclass whose hashing and comparison raise too."""

    __slots__ = ()

    def __hash__(self) -> int:
        """Refuse to hash."""
        message = "__hash__"
        raise RuntimeError(message)

    def __eq__(self, other: object) -> bool:
        """Refuse to compare."""
        message = "__eq__"
        raise RuntimeError(message)

    def __ne__(self, other: object) -> bool:
        """Refuse to compare."""
        message = "__ne__"
        raise RuntimeError(message)

    def lower(self) -> str:
        """Refuse to lower."""
        message = "lower"
        raise RuntimeError(message)


class _BadObject:
    """An object whose ``__repr__``, ``__str__`` and ``__class__`` all raise."""

    def __repr__(self) -> str:
        """Refuse to render."""
        message = "__repr__"
        raise RuntimeError(message)

    def __str__(self) -> str:
        """Refuse to render."""
        message = "__str__"
        raise RuntimeError(message)

    @property  # type: ignore[misc]
    def __class__(self) -> type:  # type: ignore[override]
        """Refuse to name a class, which ``isinstance`` would consult."""
        message = "__class__"
        raise RuntimeError(message)


def test_hint_never_calls_a_str_subclass_method() -> None:
    """A trapped ``str`` subclass still gets its hint, and none of its methods run."""
    _Trap.calls.clear()
    error = _in_miss(["name", "value"], _Trap("nmae"))
    assert error.candidates == ["name"]
    assert error.error_message.endswith(", did you mean 'name'?")
    assert _Trap.calls == []


def test_unknown_key_hint_never_calls_a_str_subclass_method() -> None:
    """A trapped subclass key is hinted and excluded from its own pool safely."""
    _Trap.calls.clear()
    with pytest.raises(MultipleInvalid) as caught:
        Schema({"name": int, "nmae": int})({_Trap("nmea"): 1})
    error = caught.value.errors[0]
    assert error.candidates == ["nmae", "name"]
    assert _Trap.calls == []

    excluded = ExtraKeysInvalid(
        suggest_value=_Trap("nmae"),
        suggest_pool=("name", "nmae"),
        suggest_exclude=_Trap("nmae"),
    )
    assert excluded.candidates == ["name"]
    assert _Trap.calls == []


def test_hint_with_a_hostile_str_subclass_does_not_raise() -> None:
    """A subclass whose hash, comparison and ``lower`` raise is matched as text."""
    error = ExtraKeysInvalid(
        suggest_value=_Hostile("nmae"),
        suggest_pool=("name", _Hostile("nmae")),
        suggest_exclude=_Hostile("nmae"),
    )
    assert error.candidates == ["name"]
    assert type(error.candidates[0]) is str


@pytest.mark.parametrize(
    "make",
    [lambda: 5, lambda: ("name",), lambda: b"name", _BadObject],
    ids=["int", "tuple", "bytes", "hostile object"],
)
def test_hint_for_a_non_string_value_is_empty(make: Callable[[], object]) -> None:
    """A value that is not a ``str`` gets no hint, and reading the error is safe."""
    value = make()
    error = InInvalid(suggest_value=value, suggest_pool=["name"], suggest_exclude=value)
    assert error.candidates == []
    assert error.msg == ""


def test_hint_ignores_a_non_string_exclusion() -> None:
    """An exclusion that is not a ``str`` filters nothing and is never compared."""
    error = ExtraKeysInvalid(
        suggest_value="nmae", suggest_pool=("name",), suggest_exclude=_BadObject()
    )
    assert error.candidates == ["name"]


def test_hint_skips_a_non_string_pool_entry() -> None:
    """A non-string pool entry is left out of the match rather than compared."""
    error = InInvalid(suggest_value="nmae", suggest_pool=[_BadObject(), "name"])  # type: ignore[list-item]
    assert error.candidates == ["name"]


class _Payload(str):  # noqa: SLOT000 - a slotless subclass is weakly referenceable
    """A ``str`` subclass, so a test can hold a weak reference to an input value."""


class _Box:
    """A non-string input value a test can hold a weak reference to."""


def _alive_after(
    build: Callable[[Any], Invalid], make: Callable[[], Any]
) -> tuple[bool, bool]:
    """Build an error from a fresh value and report whether the value survives.

    Returns whether it is still alive before and after the message is read. The
    value is made here, so no caller's frame holds it.
    """
    value = make()
    reference = weakref.ref(value)
    error = build(value)
    del value
    gc.collect()
    before = reference() is not None
    _ = error.msg
    gc.collect()
    return before, reference() is not None


@pytest.mark.parametrize(
    "build",
    [
        lambda value: InInvalid(suggest_value=value, suggest_pool=["name"]),
        lambda value: CoerceInvalid(suggest_value=value, suggest_pool=("red",)),
        lambda value: ExtraKeysInvalid(
            suggest_value=value, suggest_pool=("name",), suggest_exclude=value
        ),
    ],
    ids=["In", "Coerce", "unknown key"],
)
def test_hint_releases_the_input_once_matched(
    build: Callable[[Any], Invalid],
) -> None:
    """A hintable value is held until the hint is matched, then released."""
    assert _alive_after(build, lambda: _Payload("nmae")) == (True, False)


@pytest.mark.parametrize(
    ("build", "make"),
    [
        (lambda value: CoerceInvalid(suggest_value=value), lambda: _Payload("nmae")),
        (
            lambda value: InInvalid(suggest_value=value, suggest_pool=["name"]),
            _Box,
        ),
        (
            lambda value: InInvalid(suggest_value=value, suggest_pool=["name"]),
            lambda: _Payload("n" * (_SUGGESTION_MAX_LENGTH + 1)),
        ),
    ],
    ids=["no pool", "not a string", "too long"],
)
def test_hint_never_holds_an_unusable_input(
    build: Callable[[Any], Invalid], make: Callable[[], Any]
) -> None:
    """A value no hint can use is not held by the error at all."""
    assert _alive_after(build, make) == (False, False)


def test_coerce_without_a_pool_does_not_hold_the_input() -> None:
    """A plain ``Coerce`` failure keeps no reference to the value on the error."""
    value = _Payload("not a number")
    with pytest.raises(CoerceInvalid) as caught:
        Coerce(int)(value)
    error = caught.value
    assert error._suggest_value is _NO_SUGGESTION
    assert error.candidates == []


def test_hint_from_a_concurrent_read_wins() -> None:
    """A read that finds the hint cached by another read meanwhile returns that."""
    error = InInvalid(suggest_value="nmae", suggest_pool=["name"])
    real_match = error._match

    def match_while_another_read_finishes() -> list[str]:
        result = real_match()
        error._candidates = result
        error._release_suggestion()
        return []

    error._match = match_while_another_read_finishes  # type: ignore[method-assign]
    assert error.candidates == ["name"]


def test_a_pool_grown_past_the_cap_after_the_error_was_built_gives_no_hint() -> None:
    """The pool is the caller's list, so its size is asked again when matching."""
    pool = ["name"]
    error = InInvalid(suggest_value="nmae", suggest_pool=pool)
    pool.extend(f"option_{index}" for index in range(error_module._SUGGESTION_MAX_POOL))

    assert error.candidates == []


@pytest.mark.parametrize(
    "duplicate",
    [copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))],  # noqa: S301
)
def test_a_copied_error_still_renders(duplicate: Callable[[Any], Any]) -> None:
    """A copy holds another sentinel object, and reads as the original would."""
    cap = error_module._SUGGESTION_MAX_HINTED
    children: list[Invalid] = [
        InInvalid(suggest_value="nmae", suggest_pool=["name"]) for _ in range(cap + 1)
    ]
    collection = probatio.MultipleInvalid(children)
    unhintable = InInvalid(suggest_value=5, suggest_pool=["name"])

    assert duplicate(collection.errors[0]).candidates == ["name"]
    assert duplicate(collection.errors[cap]).candidates == []
    assert duplicate(unhintable).candidates == []
    assert "did you mean" not in duplicate(collection.errors[cap]).msg


@pytest.mark.parametrize("start", [0, 5, 30])
def test_errors_added_one_at_a_time_are_capped(start: int) -> None:
    """A collection filled through ``add`` hints as many errors as one built at once."""
    cap = error_module._SUGGESTION_MAX_HINTED

    def hintable() -> Invalid:
        return InInvalid(suggest_value="nmae", suggest_pool=["name"])

    collection = probatio.MultipleInvalid([hintable() for _ in range(start)])
    collection.add(Invalid("plain"))
    for _ in range(100):
        collection.add(hintable())

    hinted = [bool(getattr(child, "candidates", [])) for child in collection.errors]

    # The first errors that can carry a hint keep it, in the order they came.
    assert sum(hinted) == cap
    assert sum(hinted[:start]) == min(start, cap)


def test_a_callable_that_collects_its_own_errors_is_capped() -> None:
    """A validator that raises a collection it filled with ``add`` matches only the cap."""

    def collect(value: list[str]) -> list[str]:
        errors = probatio.MultipleInvalid()
        for item in value:
            try:
                In(["name", "port"])(item)
            except Invalid as error:
                errors.add(error)
        raise errors

    with pytest.raises(probatio.MultipleInvalid) as caught:
        Schema(collect)(["nmae"] * 500)

    hinted = sum("did you mean" in child.msg for child in caught.value.errors)
    assert hinted == error_module._SUGGESTION_MAX_HINTED


def test_a_pool_entry_too_long_to_match_changes_no_hint() -> None:
    """Leaving out an entry over twice the value's length loses no match."""
    value = "nmae"
    twice = "nmae" + "x" * len(value)
    pool = ["n" * 10_000, "name", twice, twice + "x"]
    error = InInvalid(suggest_value=value, suggest_pool=pool)

    expected = get_close_matches(value, pool, cutoff=error_module._SUGGESTION_CUTOFF)

    assert error.candidates == expected == ["name"]


def test_a_long_pool_does_not_cost_its_length() -> None:
    """Entries too long to match are skipped by length, without being read."""

    class Unreadable(str):
        """A pool entry that fails when anything iterates or compares it."""

        __slots__ = ()

        def __iter__(self) -> Any:
            raise AssertionError

        def __eq__(self, other: object) -> bool:
            raise AssertionError

        __hash__ = str.__hash__

    error = InInvalid(
        suggest_value="nmae", suggest_pool=[Unreadable("n" * 10_000), "name"]
    )

    assert error.candidates == ["name"]


@pytest.mark.parametrize("incremental", [False, True])
def test_nested_collections_share_one_budget(*, incremental: bool) -> None:
    """Collections a validator nests by hand spend from the budget of the outer one."""
    cap = error_module._SUGGESTION_MAX_HINTED

    def nest(value: list[str]) -> list[str]:
        inner: list[Invalid] = []
        for item in value:
            try:
                Schema([In(["name", "port"])])([item])
            except probatio.MultipleInvalid as error:
                inner.append(error)

        if not incremental:
            raise probatio.MultipleInvalid(inner)

        outer = probatio.MultipleInvalid()
        for error in inner:
            outer.add(error)
        raise outer

    # Built at once, only a collection longer than the cap is looked into; one
    # filled through ``add`` counts from the first nested collection on.
    for count in (cap - 5, cap + 10) if incremental else (cap + 10,):
        with pytest.raises(probatio.MultipleInvalid) as caught:
            Schema({"k": nest})({"k": ["nmae", "prot", "nmae"] * count})

        leaves = [
            leaf
            for child in caught.value.errors
            for leaf in child.errors  # type: ignore[attr-defined]
        ]
        assert len(leaves) == 3 * count
        assert sum("did you mean" in leaf.msg for leaf in leaves) == cap
