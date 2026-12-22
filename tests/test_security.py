"""Hardening against untrusted input: ReDoS patterns and unbounded recursion.

These cover the boundaries that matter when probatio validates data described by
an untrusted schema (a JSON Schema document) or recurses through ``Self``.
"""

from __future__ import annotations

import gc
import sys
import time
import tracemalloc
import weakref
from typing import TYPE_CHECKING, Any

import pytest

import probatio as p
from probatio.codecs import _regex_safety
from probatio.codecs._regex_safety import (
    _MAX_GROUP_DEPTH,
    _MAX_NULLABLE_DEPTH,
    _Body,
    _body_charset,
    _group_is_nullable,
    _leading_chars,
    _leading_run,
    _Reader,
    is_catastrophic,
)
from probatio.codecs.jsonschema import _nodes
from probatio.error import SchemaError
from probatio.humanize import humanize_error

if TYPE_CHECKING:
    from collections.abc import Callable

CATASTROPHIC = [
    # ECMA's \s takes a U+FEFF, which the decoder reads its \s as, too.
    "^(\\s\ufeff|\ufeff)+$",
    # Each dialect's \S takes what only the other calls whitespace.
    "^(\\S\x85|\x85)+$",
    "^(\\S\x1c|\x1c)+$",
    # Nested unbounded quantifiers.
    "(a+)+",
    "(a*)*",
    "(a+)*",
    "(a*)+",
    "^(a+)+$",
    r"(\d+)+",
    "((ab)+)+",
    "(a{1,}){2,}",
    "(a+)+tail",
    "((a+){2,})",
    # Nullable body or alternative under an unbounded quantifier.
    "(a?)+",
    "(a*)+",
    "(.*)*",
    "([a-z]*)+",
    "((ab)?)+",
    "(a|a?)+",
    "(|a)+",
    r"(a|\d?)+",
    "(a|[a-z]?)+",
    "(a|(x)?)+",
    # Overlapping alternatives (one a prefix of another) under a quantifier.
    "(a|aa)+",
    "(a|ab)+$",
    "(foo|foobar)+",
    # Adjacent unbounded quantifiers on overlapping character sets.
    "a+a+a+$",
    r"\d+\d+$",
    ".*.*",
    "[a-z]+[a-z]*",
    r"\w+\w+",
    "a+a*",
    ".+.+",
    r"[0-9]+\d+",  # the class and the escape both match digits
    r"[\d]+[\d]+",  # an escape inside a class is treated as matching anything
    "[^a]+[^b]+",  # two negated classes always overlap
    "(a[xy]b)+(a[xy]b)+",  # adjacent quantified groups (with a class inside)
    # Equal alternatives, group modifiers, bounded repeats, and class alternatives.
    "(a|a)+",
    "(a|a)*",
    "(?:a|a)+",
    "(?i:a|a)+",
    "(?P<x>a|a)+",
    "(.*a){15}$",  # a fixed repeat of an unbounded body is still exponential
    "(a+){2}",  # repeating an unbounded body backtracks
    "([a-c]|[a-c][a-c])+",  # overlapping class alternatives
    "(?=a|a)+",  # a lookahead group with overlapping alternatives
    "(?<=a|a)+",  # a lookbehind group with overlapping alternatives
    # Semantically overlapping alternatives the string compare alone would miss.
    "(ab|a[b])+",  # a literal and a single-char class that match the same string
    "(a.|ab)+",  # a wildcard atom overlapping a literal
    r"(\d|[0-9])+",  # an escape and a class spanning the same characters
    "(ab?|c)+",  # an alternative carrying a quantifier bails to overlapping
    # Bounded but variable-length runs of one character, as bad as (a+)+.
    "(a{1,3})+$",  # the classic bounded-inner-quantifier bypass
    "([a-z]{1,5})+",  # a class instead of a literal
    r"(\d{2,4})+",  # an escape, with a nonzero lower bound
    "(a{1,10}){1,10}$",  # a bounded outer repeat over a variable-length body
    "(aa{1,3})+",  # a fixed atom followed by a variable run of the same char
    "(^a{1,3})+",  # a zero-width anchor before the variable run
    "(.{1,3})+",  # a wildcard run, where every character is shared
    "(a{1,3}.)+",  # a variable run of 'a' next to a wildcard that also matches 'a'
    "(a{1,3}[^b])+",  # a variable run of 'a' next to a negated class that matches 'a'
    # Nullable bodies built from several optional atoms (not a single one).
    "(a?b?)*c$",  # two optional atoms make the body nullable
    "(a?b?c?)*$",  # three optional atoms, same shape
    "(a*b*)+",  # two zero-or-more atoms
    "((a?))*",  # a group whose only atom is optional is itself nullable
    "(a{,3})*",  # a brace whose minimum is zero is nullable, like a{0,3}
    "(^a?)*",  # a zero-width anchor in the body does not stop it being nullable
    # Overlapping runs seen through something transparent between them: a group
    # boundary, an optional atom, a zero-matching run, or a nullable group.
    "(a+)a+$",  # the run leaks out of the group
    "(?:a+)(?:a+)$",  # both runs group-wrapped
    "a+b?a+$",  # an optional atom cannot separate the runs
    "(?:a+a+)$",  # the pair sits inside a group body
    "((a+))*",  # an unquantified inner group is transparent to its parent
    "a*b*a*",  # the zero-matching middle run can vanish
    "a+(?:b?c?)a+",  # a nullable group cannot separate the runs
    "a+(a+b)",  # the group's leading run merges with the prior run
    # A repeated body whose seam is not guarded: the trailing run overlaps what
    # the next iteration can start with.
    "(x?a+)+",  # the optional lead-in can vanish, merging the a-runs
    "(a+b?)+",  # the optional tail can vanish, merging the a-runs
    # An alternative with an exposed run beside one without still leaks it.
    "(a+|bc)a+",
    # Nesting past the analysis depth cap fails closed.
    "(" * 25 + "a+" + ")" * 25,
    # The whole-pattern scan skips a lookaround, so a repeated one is scanned
    # for the first time by the repeat-boundary check.
    "(?=(a+a+))+",
    # A stray ")" takes the depth below zero; a "(" brings it back, and the
    # "|" inside that group then splits the top level.
    "a)(b|c+c+",
    # An anchor in an alternative compares as the literal it is spelled with.
    "(^a|^a)+",
    # A stray "{" read as a literal makes the overlap comparison bail.
    "(a|{)+",
    # An escaped "]" ends the class for the atom reader, so the "(" after it
    # opens a group there, while the structural walk still sees one class.
    r"[\](](b+)+",
]

SAFE = [
    "abc",
    "a+",
    "a*",
    "(ab)+",
    "[a-z]+",
    "(a+)b",
    r"\(a+\)+",
    "(?:ab)+",
    "a{2,5}",
    "(ab){2,5}",
    "(foo|bar)+",
    "(jpg|png|gif)+",
    "(a|b|c)*",
    "(abc|def)*",
    "(ab?)+",
    "^[a-z0-9_]+$",
    "(a+)?",
    "{2,}",
    "(a{2)",
    "(a{)*",  # a malformed brace is not a zero-allowing quantifier, so not nullable
    # Adjacent quantifiers on disjoint character sets do not backtrack.
    "a+b+",
    r"\w+\s+\w+",
    r"\d+\D+",
    "[a-z]+[0-9]+",
    r"https?://\w+",
    r"a+\d+",
    # Odd-but-parseable shapes the scanner must walk without tripping.
    r"\bword",  # a zero-width escape, treated as matching anything
    "x[abc",  # an unterminated class
    "(abc",  # an unterminated group
    "b\\",  # a trailing backslash
    "[z-a]+[z-a]+",  # an inverted range yields an empty (non-overlapping) set
    "ab)cd",  # a stray closing parenthesis
    "a+?b",  # a lazy quantifier
    "(a|a){2",  # an unterminated brace quantifier is not a repeat
    "(a|a){x}",  # a malformed brace quantifier is not a repeat
    # Distinct alternatives that diverge on a later atom never co-match.
    "(cat|car)+",  # the third character differs
    "(ab|ac)+",  # the second character differs
    # Variable inner quantifiers whose run is broken by a disjoint separator.
    r"(\d{1,3}\.){3}\d{1,3}",  # the dotted-quad shape: digits split by a literal dot
    "(ab{1,3})+",  # the variable run of b is anchored by the leading a
    "(a{1,3}x)+",  # the variable run of a is closed by a mandatory x
    "(a{3})+",  # a fixed count is one length, so no ambiguous split
    "(a{1,3}(b))+",  # a nested group in the body is left to the other checks
    "(a{x,y})+",  # a non-numeric brace is a literal, not a variable repeat
    "(a{1-2})+",  # a brace int() cannot read is no repeat
    "(a{.})+",  # nor is one that does not even look like a number
    "(a{²})+",  # a digit int() refuses (a superscript) does not raise
    "(^a|^b)+",  # anchored alternatives that diverge on the next atom
    "(a\\",  # an unterminated group ending in a lone backslash
    r"[\](](b)",  # the group the atom reader finds was matched already
    r"[\](](b",  # and one that never closes
    # A repeated body with an unbounded quantifier is fine when a mandatory
    # disjoint atom guards every iteration seam.
    "^[a-z0-9]+(?:[._-][a-z0-9]+)*$",  # the slug idiom
    "^[a-z]+(-[a-z]+)*$",  # hyphenated words, same shape
    "(a+b)+",  # the mandatory disjoint tail closes each iteration
    "(ba+)+",  # the mandatory disjoint lead opens each iteration
    r"(\w+\s)+$",  # words separated by mandatory whitespace
    "^([a-z]+[0-9]+)+$",  # two disjoint runs per iteration, seam still guarded
    # The separated overlap X+cX+ is quadratic, not exponential, and it is the
    # shape of the canonical email pattern; it deliberately passes.
    r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$",
]


@pytest.mark.parametrize("pattern", CATASTROPHIC)
def test_detector_flags_catastrophic_patterns(pattern: str) -> None:
    """A catastrophically backtracking pattern is detected."""
    assert is_catastrophic(pattern) is True


@pytest.mark.parametrize("pattern", SAFE)
def test_detector_passes_safe_patterns(pattern: str) -> None:
    """A pattern without nested unbounded quantifiers is allowed."""
    assert is_catastrophic(pattern) is False


def _body(pattern: str) -> _Body:
    """Read ``pattern`` into its top-level alternatives."""
    return _Reader(pattern).body(0, len(pattern))


@pytest.mark.parametrize(
    "quantifier",
    # ``{2,}`` varies too, though the run check rarely reaches an unbounded brace.
    ["+", "?", "{1,3}", "{2,}"],
)
def test_quantifier_is_variable_for_varying_repeats(quantifier: str) -> None:
    """A quantifier spanning more than one count is reported as variable."""
    assert _body("a" + quantifier)[0][0].repeat.variable is True


@pytest.mark.parametrize(
    "quantifier",
    [
        "{3}",  # a fixed count
        "",  # a bare atom repeats exactly once
        "{",  # a malformed brace is not a quantifier
        "{x,y}",  # a non-numeric brace is a literal
    ],
)
def test_quantifier_is_variable_for_fixed_repeats(quantifier: str) -> None:
    """A fixed or non-quantifier shape is not reported as variable."""
    assert _body("a" + quantifier)[0][0].repeat.variable is False


def test_detector_caps_huge_alternations_without_quadratic_cost() -> None:
    """A repeated group with a huge alternation is flagged fast, not analyzed O(n^2)."""
    pattern = "(" + "|".join(["a"] * 5000) + ")+"

    start = time.perf_counter()
    flagged = is_catastrophic(pattern)
    elapsed = time.perf_counter() - start

    assert flagged is True
    assert elapsed < 1.0  # the pairwise scan is skipped past the cap


def test_detector_does_not_expand_giant_character_classes() -> None:
    """A class spanning the whole codepoint range is handled fast, not materialized."""
    huge = "[ -" + chr(0x10FFFF) + "]"
    pattern = "(" + "|".join(huge for _ in range(40)) + ")+"

    start = time.perf_counter()
    is_catastrophic(pattern)

    assert time.perf_counter() - start < 1.0  # the range is treated as ANY, not built


def test_detector_caps_classes_built_from_many_ranges() -> None:
    """Many medium ranges that sum past the cap are treated as ANY, not materialized."""
    ranges = "".join(
        chr(0x100 + i * 0x100) + "-" + chr(0x100 + i * 0x100 + 0x90) for i in range(20)
    )
    pattern = "([" + ranges + "]|x)+"

    start = time.perf_counter()
    assert is_catastrophic(pattern) is True
    assert time.perf_counter() - start < 1.0


def test_detector_bounds_deeply_nested_nullable_groups() -> None:
    """Group nesting past the nullability-recursion cap is treated as nullable, fast."""
    pattern = "(" * 22 + "a?" + ")" * 22 + "*"

    start = time.perf_counter()
    assert is_catastrophic(pattern) is True
    assert time.perf_counter() - start < 1.0


@pytest.mark.skipif(
    sys.implementation.name != "cpython",
    reason="relies on reference counting freeing an object without the collector",
)
@pytest.mark.parametrize("pattern", ["(ab)", "(a+)+", "((a)|(b))*c"])
def test_detector_leaves_no_reader_cycle_behind(
    pattern: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished check frees its reader without waiting for the cyclic collector."""
    readers: list[weakref.ref[_Reader]] = []

    class TrackedReader(_Reader):
        def __init__(self, text: str) -> None:
            super().__init__(text)
            readers.append(weakref.ref(self))

    monkeypatch.setattr(_regex_safety, "_Reader", TrackedReader)
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        is_catastrophic(pattern)
        assert readers
        assert all(reader() is None for reader in readers)
    finally:
        if was_enabled:
            gc.enable()


def _wide_classes(count: int) -> str:
    """Return ``count`` distinct classes of a thousand characters each."""
    return "".join(f"[{chr(0x100 + i)}-{chr(0x100 + i + 999)}]" for i in range(count))


def test_detector_bounds_memory_across_many_wide_classes() -> None:
    """Thousands of wide classes stay within a few megabytes, not hundreds."""
    tracemalloc.start()
    try:
        is_catastrophic("[\u0100-\u04fe]" * 4096)
        is_catastrophic(_wide_classes(2000))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 16_000_000


def test_detector_reads_classes_past_the_budget_as_any() -> None:
    """Once the expansion budget is spent, a further class overlaps everything."""
    assert is_catastrophic(_wide_classes(16) + "a+[b]+") is False
    assert is_catastrophic(_wide_classes(17) + "a+[b]+") is True


def test_detector_refuses_patterns_too_costly_to_read() -> None:
    """A brace spanning nested groups is refused fast, not read quadratically."""
    nesting = 1000
    pattern = "(a{" * nesting + "}" + "x" * nesting + "){2}" * nesting

    # Timed on its own: tracing allocations slows the guard several times over.
    start = time.perf_counter()
    assert is_catastrophic(pattern) is True
    assert time.perf_counter() - start < 2.0

    tracemalloc.start()
    try:
        is_catastrophic(pattern)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 32_000_000


def test_detector_reads_deep_nesting_without_recursion() -> None:
    """A hundred thousand open groups are refused fast, not with a RecursionError."""
    start = time.perf_counter()
    assert is_catastrophic("(" * 100_000) is True
    assert is_catastrophic("(" * 50_000 + ")" * 50_000) is True
    assert time.perf_counter() - start < 1.0


def test_detector_indexes_long_patterns() -> None:
    """A long pattern searches through an index, so unclosed classes stay linear."""
    # About 0.15s locally, but a busy CI runner has taken over a second, so the
    # budget is wide. It only has to tell linear from quadratic: rescanning the
    # rest of the pattern per unclosed ``[`` in Python takes some 40s here.
    start = time.perf_counter()
    assert is_catastrophic("[" * 100_000) is False
    assert time.perf_counter() - start < 10.0

    padding = "x" * 1000
    assert is_catastrophic(padding + "[ab]+[ab]+") is True
    assert is_catastrophic(padding + "[ab") is False


@pytest.mark.parametrize(
    ("bound", "expected"),
    [
        # Past the digit limit of int(): zeros still read as a zero lower
        # bound, so the body is nullable; nines read as no number at all.
        ("0" * 5000, True),
        ("9" * 5000, False),
        ("9" * 5000 + ",", True),
    ],
)
def test_detector_reads_huge_brace_bounds_without_raising(
    bound: str,
    expected: bool,  # noqa: FBT001
) -> None:
    """A brace bound too long for int() is judged, never raised out of the guard."""
    assert is_catastrophic("(a{" + bound + "})+") is expected


def test_from_json_schema_rejects_catastrophic_pattern() -> None:
    """An untrusted schema with a catastrophic pattern is refused at decode time."""
    with pytest.raises(SchemaError, match="catastrophic"):
        p.from_json_schema({"type": "string", "pattern": "(a+)+$"})


def test_from_json_schema_accepts_a_safe_pattern() -> None:
    """A safe pattern decodes into a working Match validator."""
    schema = p.from_json_schema({"type": "string", "pattern": "^[a-z]+$"})
    assert schema("abc") == "abc"
    with pytest.raises(p.MultipleInvalid):
        schema("ABC")


def test_from_json_schema_rejects_a_non_string_pattern() -> None:
    """A non-string 'pattern' is refused at decode time, not at validation."""
    with pytest.raises(SchemaError, match="must be a string"):
        p.from_json_schema({"type": "string", "pattern": 1})


def test_from_json_schema_recursive_ref_is_depth_guarded() -> None:
    """A recursive $ref does not let deep data crash with a RecursionError."""
    schema = p.from_json_schema(
        {
            "$ref": "#/$defs/node",
            "$defs": {
                "node": {
                    "type": "object",
                    "properties": {"next": {"$ref": "#/$defs/node"}},
                    "additionalProperties": True,
                },
            },
        },
    )
    deep: dict = {}
    current = deep
    for _ in range(5000):
        current["next"] = {}
        current = current["next"]

    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        schema(deep)


# How many times a test lets a ``$ref`` validate before it calls the work runaway.
# Every schema below takes a few hundred at most when each reference validates a
# value once; doubling per level, they would take a trillion.
_REF_CALL_LIMIT = 10_000


@pytest.fixture
def ref_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count ``$ref`` validations, failing fast once they run away."""
    calls = [0]
    validate = _nodes._DeferredRef.__call__

    def counted(self: _nodes._DeferredRef, data: object) -> object:
        """Count this validation, then run it."""
        calls[0] += 1
        if calls[0] > _REF_CALL_LIMIT:
            message = "runaway $ref validation"
            raise RuntimeError(message)
        return validate(self, data)

    monkeypatch.setattr(_nodes._DeferredRef, "__call__", counted)
    return calls


def _ref(index: int) -> dict:
    """A reference to the definition ``d<index>``."""
    return {"$ref": f"#/$defs/d{index}"}


def _diamond(levels: int, branches: Callable[[int], dict], leaf: dict) -> p.Schema:
    """Decode definitions that each send their value to the next one twice.

    ``branches(i)`` builds definition ``i`` from references to ``i + 1``; the last
    definition is ``leaf``. Validating naively costs two to the ``levels``.
    """
    defs = {f"d{index}": branches(index) for index in range(levels)}
    defs[f"d{levels}"] = leaf
    return p.from_json_schema({"$defs": defs, "$ref": "#/$defs/d0"})


def _twice(keyword: str) -> Callable[[int], dict]:
    """Branches for ``_diamond``: the next definition twice under ``keyword``.

    A ``oneOf`` gets a second branch that can never match beside the first, so
    one branch matching still means exactly one.
    """
    if keyword == "oneOf":
        return lambda index: {
            "oneOf": [
                _ref(index + 1),
                {"allOf": [_ref(index + 1), {"type": "null"}]},
            ],
        }
    return lambda index: {keyword: [_ref(index + 1), _ref(index + 1)]}


@pytest.mark.parametrize(("value", "accepted"), [("x", True), (1, False)])
def test_from_json_schema_ref_loop_without_a_data_step_ends(
    ref_calls: list[int],
    value: object,
    accepted: bool,  # noqa: FBT001
) -> None:
    """A $ref that re-enters its own value under a combinator ends cleanly."""
    schema = p.from_json_schema(
        {"anyOf": [{"$ref": "#"}, {"$ref": "#"}, {"type": "string"}]},
    )

    if accepted:
        assert schema(value) == value
    else:
        with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
            schema(value)
    assert ref_calls[0] < 10


@pytest.mark.parametrize(
    "document",
    [
        {"$ref": "#"},
        {
            "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
            "$ref": "#/$defs/a",
        },
    ],
)
def test_from_json_schema_plain_ref_loop_ends_at_once(
    ref_calls: list[int],
    document: dict,
) -> None:
    """A $ref loop that never reaches a keyword is rejected without recursing deep."""
    schema = p.from_json_schema(document)

    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        schema(1)
    assert ref_calls[0] < 10


@pytest.mark.parametrize("keyword", ["allOf", "anyOf", "oneOf"])
@pytest.mark.parametrize(("value", "accepted"), [(1, True), ("x", False)])
def test_from_json_schema_ref_diamond_is_linear(
    ref_calls: list[int],
    keyword: str,
    value: object,
    accepted: bool,  # noqa: FBT001
) -> None:
    """Definitions naming the next one twice validate in linear, not doubling, work."""
    schema = _diamond(40, _twice(keyword), {"type": "integer"})

    if accepted:
        assert schema(value) == value
    else:
        with pytest.raises(p.MultipleInvalid):
            schema(value)
    assert ref_calls[0] < 400


@pytest.mark.parametrize("keyword", ["allOf", "anyOf", "oneOf"])
def test_from_json_schema_ref_diamond_of_objects_is_linear(
    ref_calls: list[int],
    keyword: str,
) -> None:
    """An object diamond stays linear, though an allOf feeds each output onward."""
    leaf = {"type": "object", "properties": {"a": {"type": "integer"}}}
    schema = _diamond(40, _twice(keyword), leaf)

    assert schema({"a": 1}) == {"a": 1}
    assert ref_calls[0] < 400


@pytest.mark.parametrize("keyword", ["allOf", "anyOf", "oneOf"])
def test_from_json_schema_ref_diamond_accepts_and_rejects_rightly(
    keyword: str,
) -> None:
    """A diamond still accepts what its leaf accepts and rejects the rest, path and all."""
    leaf = {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "required": ["a"],
    }
    schema = _diamond(5, _twice(keyword), leaf)

    assert schema({"a": 1}) == {"a": 1}
    with pytest.raises(p.MultipleInvalid):
        schema({})
    with pytest.raises(p.MultipleInvalid, match="expected integer") as excinfo:
        schema({"a": "x"})
    if keyword != "oneOf":
        # A oneOf reports its own count at its own place, joining the branch texts.
        assert excinfo.value.path == ["a"]


def test_from_json_schema_plain_duplicate_one_of_matches_twice() -> None:
    """A oneOf naming one definition twice still rejects a value both branches match."""
    schema = p.from_json_schema(
        {
            "$defs": {"int": {"type": "integer"}},
            "oneOf": [{"$ref": "#/$defs/int"}, {"$ref": "#/$defs/int"}],
        },
    )

    with pytest.raises(p.MultipleInvalid, match="matched 2"):
        schema(1)


def _tree() -> p.Schema:
    """A recursive tree: each node a name and a list of child nodes."""
    return p.from_json_schema(
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "children": {"type": "array", "items": {"$ref": "#"}},
            },
        },
    )


def test_from_json_schema_recursive_tree_validates_nested_data() -> None:
    """A recursive $ref tree accepts nested data, repeated subtrees included."""
    shared = {"name": "leaf", "children": []}
    tree = {
        "name": "root",
        "children": [
            {"name": "a", "children": [shared, shared]},
            {"name": "b", "children": [{"name": "c", "children": [shared]}]},
        ],
    }

    assert _tree()(tree) == tree


def test_from_json_schema_recursive_tree_reports_a_deep_bad_leaf() -> None:
    """A bad leaf deep in a recursive $ref tree is reported at its own path."""
    tree = {
        "name": "root",
        "children": [
            {"name": "a", "children": []},
            {"name": "b", "children": [{"name": "c", "children": [{"name": 1}]}]},
        ],
    }

    with pytest.raises(p.MultipleInvalid) as excinfo:
        _tree()(tree)
    assert excinfo.value.path == [
        "children",
        1,
        "children",
        0,
        "children",
        0,
        "name",
    ]


def test_from_json_schema_repeated_ref_failure_keeps_each_path() -> None:
    """One bad value reached twice through a $ref is reported at both of its paths."""
    schema = p.from_json_schema(
        {
            "$defs": {
                "node": {"type": "object", "properties": {"n": {"type": "integer"}}}
            },
            "type": "object",
            "properties": {
                "first": {"$ref": "#/$defs/node"},
                "second": {"$ref": "#/$defs/node"},
            },
        },
    )
    shared = {"n": "x"}

    with pytest.raises(p.MultipleInvalid) as excinfo:
        schema({"first": shared, "second": shared})
    assert sorted(error.path for error in excinfo.value.errors) == [
        ["first", "n"],
        ["second", "n"],
    ]


def test_from_json_schema_repeated_ref_failure_stays_secret() -> None:
    """A writeOnly failure answered from the $ref memo is still marked secret."""
    schema = p.from_json_schema(
        {
            "$defs": {
                "login": {
                    "type": "object",
                    "properties": {"pw": {"type": "string", "writeOnly": True}},
                },
                # Under a root $ref the two logins share one validation's memo.
                "pair": {
                    "type": "object",
                    "properties": {
                        "first": {"$ref": "#/$defs/login"},
                        "second": {"$ref": "#/$defs/login"},
                    },
                },
            },
            "$ref": "#/$defs/pair",
        },
    )
    shared = {"pw": 12345}
    data = {"first": shared, "second": shared}

    with pytest.raises(p.MultipleInvalid) as excinfo:
        schema(data)
    errors = sorted(excinfo.value.errors, key=lambda error: error.path)
    assert [error.path for error in errors] == [["first", "pw"], ["second", "pw"]]
    assert all(error.secret for error in errors)
    assert "12345" not in humanize_error(data, excinfo.value)


class _RefusingDict(dict[str, Any]):
    """A dict whose items() raises, as hostile data may."""

    def items(self) -> Any:
        """Refuse with an error that is not a validation failure."""
        msg = "no items for you"
        raise RuntimeError(msg)


def test_from_json_schema_ref_lets_a_foreign_error_through() -> None:
    """An error that is no validation failure leaves a $ref as itself, unremembered."""
    schema = p.from_json_schema(
        {
            "$defs": {"node": {"type": "object", "properties": {"n": {}}}},
            "$ref": "#/$defs/node",
        },
    )

    with pytest.raises(RuntimeError, match="no items for you"):
        schema(_RefusingDict(n=1))
    assert schema({"n": 1}) == {"n": 1}


def test_developer_match_is_not_restricted() -> None:
    """A developer-written Match accepts any pattern, matching voluptuous."""
    # Building it must not raise; the trust boundary is the untrusted decode path.
    assert p.Schema(p.Match("(a+)+"))("aaa") == "aaa"


def test_from_json_schema_rejects_too_deep_a_document() -> None:
    """A pathologically nested schema is refused, not a RecursionError."""
    node: dict = {"type": "object", "properties": {}}
    deepest = node
    for _ in range(500):
        child: dict = {"type": "object", "properties": {}}
        deepest["properties"]["next"] = child
        deepest = child

    with pytest.raises(SchemaError, match="nests deeper"):
        p.from_json_schema(node)


def test_from_json_schema_rejects_a_deep_contains_chain() -> None:
    """A deeply nested typeless 'contains' is refused, not a RecursionError.

    The contains decode path spends more stack frames per level than the object
    path, so it is the case most likely to overflow before the depth guard fires.
    """
    node: dict = {"type": "integer"}
    for _ in range(500):
        node = {"contains": node}

    with pytest.raises(SchemaError, match="nests deeper"):
        p.from_json_schema(node)


@pytest.mark.parametrize("element", [["x"], {"a": 1}])
def test_from_json_schema_rejects_unhashable_required(element: object) -> None:
    """A non-string 'required' entry is refused with a clean SchemaError, not a TypeError."""
    with pytest.raises(SchemaError, match="required"):
        p.from_json_schema({"type": "object", "required": [element]})


def _recursive_schema() -> p.Schema:
    """A Self-recursive schema: a value with an optional nested 'next'."""
    return p.Schema({p.Required("v"): int, p.Optional("next"): p.Self})


def _nested_data(depth: int) -> dict:
    """Build data nested ``depth`` levels deep through the 'next' key."""
    root: dict = {"v": 1}
    current = root
    for _ in range(depth):
        current["next"] = {"v": 1}
        current = current["next"]
    return root


def test_self_accepts_reasonable_depth() -> None:
    """A modestly nested recursive structure validates fine."""
    assert _recursive_schema()(_nested_data(10)) is not None


def test_self_rejects_pathological_depth() -> None:
    """Very deep data raises a clean Invalid, never a RecursionError."""
    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        _recursive_schema()(_nested_data(5000))


def test_self_rejects_cyclic_data() -> None:
    """Self-referential data is rejected cleanly, not as a RecursionError."""
    cyclic: dict = {"v": 1}
    cyclic["next"] = cyclic

    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        _recursive_schema()(cyclic)


def test_exposure_helpers_fail_closed_past_the_depth_cap() -> None:
    """Each recursive exposure helper degrades to ANY (or blocks) at its cap."""

    assert _leading_run(_body("a+")[0], _MAX_GROUP_DEPTH) is None
    assert _leading_chars(_body("a"), _MAX_GROUP_DEPTH) is None
    assert _body_charset(_body("a"), _MAX_GROUP_DEPTH) is None


def test_group_nullability_assumes_nullable_past_the_depth_cap() -> None:
    """Nullability analysis past its cap assumes nullable (conservative)."""

    group = _body("(a)")[0][0]
    assert _group_is_nullable(group, _MAX_NULLABLE_DEPTH) is True


def test_body_charset_skips_lookarounds() -> None:
    """A lookaround inside a body contributes no characters to its charset."""

    assert _body_charset(_body("(?=x)b"), 0) == frozenset("b")


def test_leading_run_walks_anchors_lookarounds_and_groups() -> None:
    """The leading-run walk sees through anchors, lookarounds, and groups."""

    assert _leading_run(_body("^b?a+")[0], 0) == frozenset("a")
    assert _leading_run(_body("(?=x)a+")[0], 0) == frozenset("a")
    assert _leading_run(_body("(a+)b")[0], 0) == frozenset("a")
    assert _leading_run(_body("(a?)b+")[0], 0) == frozenset("b")


def test_leading_chars_walks_lookarounds() -> None:
    """The leading-chars walk skips a lookaround and reads the real first atom."""

    assert _leading_chars(_body("(?=x)ab"), 0) == frozenset("a")
