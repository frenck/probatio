r"""Catch catastrophically backtracking regular expressions before compiling them.

``from_json_schema`` turns a JSON Schema ``pattern`` into a ``Match`` validator,
and a ``pattern`` can come from an untrusted document. Python's ``re`` engine
backtracks, so a pattern like ``(a+)+$`` runs in exponential time on crafted
input: a denial-of-service vector when the schema author is not trusted.

There is no safe timeout for ``re`` in pure Python, so this module rejects the
common catastrophic shapes up front. One family is an unbounded quantifier on a
group that can match the same input more than one way:

- nested quantifiers: ``(a+)+``, ``(a*)*``;
- a nullable body or alternative: ``(a?)+``, ``(a|a?)+``;
- overlapping alternatives where one is a prefix of another: ``(a|aa)+``;
- a variable-length run of one character: ``(a{1,3})+``, ``([a-z]{1,5})+``;
- the same, hidden behind an inner group, an optional part or a bounded
  repeat: ``((a|a))+``, ``(a(?:a)?)+``, ``((a{1,30})){1,30}``. A small
  automaton of the body catches these (see ``_matches_two_ways``).

A group needs no quantifier to cost the same: one that matches an input two
ways, written out twenty times, is a repeat of twenty (``(?:a|a)(?:a|a)...``).
Those spend from the budget of paths the short repeats share (see
``_unrepeated_paths``).

The other family is two adjacent unbounded quantifiers on atoms whose character
sets overlap, where the engine can split the input between them many ways:

- ``a+a+``, ``\d+\d+``, ``.*.*``, ``[a-z]+[a-z]*``;
- the same pair seen through anything transparent between the runs: a group
  boundary (``(a+)a+``, ``(?:a+a+)``), an optional atom (``a+b?a+``), a
  zero-matching run (``a*b*a*``), or a zero-width assertion (``a+\Ba+``).

Disjoint adjacent quantifiers (``\w+\s+``, ``\d+\D+``) do not backtrack and are
left alone. So is a repeated group whose iterations cannot merge because a
mandatory disjoint atom guards the seam: ``(?:[._-][a-z0-9]+)*`` (the slug
idiom) and ``(a+b)+`` are linear and pass. The *separated* overlap ``X+cX+``
with ``c`` in ``X`` also passes: it is polynomial rather than exponential, and
it is the shape of the canonical email pattern; refusing it would push users to
disable the guard entirely. Each further run the separators cannot pin raises
the degree, though, so a chain of them is capped (``_MAX_SEPARATED_RUNS``).

Syntax ECMA-262 does not have and that would change how the rest reads (an
inline comment, a conditional, the verbose flag) is refused outright. Python
compiles it, but no JSON Schema consumer elsewhere would. ``(?i)`` stays: the
pattern is read with both cases of every letter.

The pattern is read once into a small tree: a body is a tuple of alternatives,
an alternative a tuple of items (an anchor, an atom with its character set, or
a group), and an atom or a group carries its quantifier. Every check above is a
fold over that tree. A group's body is read only when a check first looks
inside it, so adversarial nesting costs no more than the levels the checks
visit, and every recursive fold stops at a depth cap.

This is a heuristic, not a proof. It targets the dominant catastrophic shapes,
not every pathological pattern (a disjoint alternation like ``(foo|bar)+`` is
left alone, since it does not backtrack). Treat it as defense in depth for the
untrusted decode path, not a guarantee. Developer-written ``Match`` patterns are
not checked, matching voluptuous; only the untrusted decode path uses this.
"""

from __future__ import annotations

import re
import sys
from bisect import bisect_left
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

# A repeat of this many or more on an ambiguous body backtracks dangerously, so a
# fixed ``{n}`` of two or more is treated like ``+``/``*``.
_MIN_DANGEROUS_REPEAT = 2

# Above this many alternatives in one group, the pairwise overlap scan is skipped
# and the group is treated as ambiguous, so analysis cannot itself become a DoS.
_MAX_ALTERNATIVES = 50

# A character class is never expanded past this many codepoints; a wider range is
# treated as ANY instead, so a crafted ``[\\x00-\\U0010ffff]`` cannot hang the guard.
_MAX_CLASS_SIZE = 1024

# The tree keeps every class it expands, so the per-class cap alone does not
# bound memory: hundreds of distinct wide classes would hold hundreds of large
# sets at once. Past this many expanded characters in one pattern, a further
# class reads as ANY, which is conservative.
_MAX_EXPANDED_CHARS = 16 * _MAX_CLASS_SIZE

# How many tree items a pattern may read into per character of its source. A
# well-formed pattern reads each character once or twice, but a brace that
# runs across group boundaries (``(a{(a{...}``) makes every nested body re-read
# the rest of the pattern, which grows with the square of its length. Past
# this budget the pattern is refused (fail closed), so neither memory nor time
# can run away on crafted input.
_ITEMS_PER_CHAR = 8
_MIN_ITEM_BUDGET = 4096

# Deepest group nesting the nullability check recurses into; past it a group body
# is conservatively treated as nullable, bounding the work on adversarial nesting.
_MAX_NULLABLE_DEPTH = 20

# Deepest group nesting the run-exposure analysis recurses into; past it a
# pattern is treated as catastrophic (fail closed on the untrusted decode path).
_MAX_GROUP_DEPTH = 20

# The group prefixes that make a lookaround: zero-width, so transparent to a run.
_LOOKAROUND_PREFIXES = ("?=", "?!", "?<=", "?<!")

# An escape, taken whole so the character it escapes is skipped, or a ``]``
# that stands on its own.
_ESCAPE_OR_CLASS_CLOSE = re.compile(r"\\.|(\])", re.DOTALL)

# Up to this length a pattern is searched directly; past it the positions of a
# searched character are indexed once, so repeated searches stay logarithmic.
_DIRECT_SEARCH_LIMIT = 512

# How many alternating runs one path may hold, each separated from the last
# only by atoms it could have taken itself (``X+cX+``, ``.*a.*a``). Each such
# run lets the engine try every split point, so k runs cost n^k, and a search
# that is not anchored at the start adds one more factor. On 800 characters
# ``\w+c\w+$`` (two runs, searched) and ``^\S+@\S+\.\S+$`` (three, anchored)
# take some 0.1s and grow with the cube; one more run takes seconds. So two
# runs pass, three when the alternative starts with ``^``.
_MAX_SEPARATED_RUNS = 2

# A bounded repeat inside a repeated group is spelled out copy by copy for the
# ambiguity search, up to this many copies: enough for the common shapes (a
# hostname label's ``{0,61}``, a SHA-256's ``{64}``). A larger bound reads as
# unbounded, which only adds matches, so it errs toward refusing.
_MAX_SPELLED_REPEAT = 64

# A body that matches one string two ways costs ways^n over n iterations. A
# repeat bounded to this many stays small (a two-way body gives 16 paths), and
# the common dotted-quad ``(?:[01]?[0-9][0-9]?\.){3}`` is exactly that shape;
# at twenty iterations the same body takes 80ms, doubling each time.
_FEW_ITERATIONS = 4

# The allowance holds only while the ways through one iteration, to the power
# of the iterations, stay within this. The ways are an upper bound taken from
# the body's shape (see ``_ways``): the dotted quad's body counts four, sixty-
# four over its three iterations.
_MAX_FEW_PATHS = 256
_TOO_MANY_PATHS = _MAX_FEW_PATHS + 1

# Every repeat that passes on that allowance multiplies the paths of the ones
# before it, so the pattern as a whole gets this many: two dotted quads (an
# address range) fit with room to spare, ten ``((a|a)){4}`` in a row do not.
_MAX_ALLOWED_PATHS = 1 << 16

# A short bounded run (``\w{1,8}``, ``\w?``) is no run by that count, but each
# one in a chain still multiplies the ways to split it by its width: thirty
# ``\w?`` in a row take minutes. So a chain gets a budget of ways, smaller the
# more long runs it holds, since each of those multiplies the work by the
# length of the input. The entry is the budget for that many long runs.
# Measured on 800 characters, each budget stays under half a second, and a
# search that is not anchored at the start, which tries again from every
# position, gets the budget of one more run. At the limit of long runs a
# single optional atom still fits (``.*a.*b.?``). A phone number's handful of
# optional separators stays far below the first entry.
_MAX_CHAINED_SPREAD = (1 << 16, 1 << 16, 1 << 6, 2)
_MAX_SEARCHED_CHAINED_SPREAD = (1 << 10, 1 << 6, 2, 1)
_TOO_WIDE = (1 << 16) + 1

# How many runs one path is followed inside at once. Past it they fold into
# one, conservatively; it takes that many optional atoms over different
# characters in a row.
_MAX_LIVE_RUNS = 16

# The ambiguity search walks pairs of states, quadratic in a group's size, so
# it runs on a budget proportional to the pattern; past it the pattern is
# refused (fail closed), like one too costly to read.
_STEPS_PER_CHAR = 64
_MIN_STEP_BUDGET = 1 << 16

# The most the search may spend, however long the pattern. Every step stores
# a pair, so a budget that only grows with the pattern lets one of a hundred
# thousand characters take ten seconds and most of a gigabyte to judge. This
# is what a pattern of some four thousand characters gets; a longer one that
# needs no more search than that (a long list of words) still passes.
_MAX_STEP_BUDGET = 1 << 18

# Python syntax ECMA-262 does not have, and that changes how the rest of the
# pattern reads: an inline comment ``(?#...)``, a conditional ``(?(1)a|b)``,
# a named backreference ``(?P=name)``, an atomic group ``(?>...)``, the verbose
# flag (``(?x)``, ``(?ix:...)``), which turns whitespace and ``#`` into nothing,
# and the scoped Unicode flag (``(?u:...)``), under which ``\w`` and ``\d`` take
# far more than the ASCII the decoder compiles them as. Read naively, each
# hides what the pattern matches (``(a+(?#x))+``, ``(?u:(\w|é)+)``); refusing
# them is simpler than reading them, and no JSON Schema consumer outside Python
# could compile them anyway. Matched at a parenthesis that opens a group (see
# ``_opens_group_with``). A global ``(?u)`` is left to the compiler, which
# refuses it beside the ASCII flag.
_UNREAD_SYNTAX = re.compile(r"\(\?(?:#|\(|P=|>|[aiLmsux-]*x|[aiLmsx-]*u[aiLmsux-]*:)")

# An escape longer than its letter: a character by its number (``\xHH``,
# ``\uHHHH``, ``\UHHHHHHHH``, three octal digits, or ``\0`` and up to two
# more), a character by its name, or a backreference of one or two digits.
# A name is read up to a fixed length, longer than any Unicode has, so a ``{``
# that never closes is not searched for to the end of the pattern each time.
_NUMBERED_ESCAPE = re.compile(
    r"\\(?:"
    r"x(?P<hex2>[0-9a-fA-F]{2})"
    r"|u(?P<hex4>[0-9a-fA-F]{4})"
    r"|U(?P<hex8>[0-9a-fA-F]{8})"
    r"|(?P<octal>[0-7]{3}|0[0-7]{0,2})"
    r"|N\{[^}]{0,128}\}"
    r"|[1-9][0-9]?"
    r")"
)

# A backreference by number: one or two digits that do not spell an octal
# character (three octal digits do).
_BACKREFERENCE = re.compile(r"\\(?![0-7]{3})(?P<number>[1-9][0-9]?)")

# A group that captures: a bare ``(`` or a named ``(?P<name>``.
_CAPTURING_GROUP = re.compile(r"\((?!\?)|\(\?P<")

# A group body that always matches exactly one character: alternatives that are
# each one literal, one escaped punctuation mark, one of ``\d \w \s`` or one
# class without a backslash in it.
_ONE_CHARACTER = r"(?:[^\\\[\]()|*+?{}^$.]|\\[^0-9A-Za-z]|\\[dws]|\[[^\]\\]+\])"
_ONE_CHARACTER_BODY = re.compile(rf"{_ONE_CHARACTER}(?:\|{_ONE_CHARACTER})*")

# A flag group that names ``i``, global or scoped: the pattern ignores case.
# The flags before the ``i`` leave it out, so a long run of them is read once.
_IGNORE_CASE_FLAG = re.compile(r"\(\?[aLmsux-]*i[aiLmsux-]*[:)]")

# A brace the engine reads as a quantifier: ``{2}``, ``{2,}``, ``{,3}``,
# ``{2,3}`` or ``{,}``, in ASCII digits. Any other ``{`` is the literal
# character, and so is the text after it (``a{x}``, ``a{2``, ``a{}``).
_BRACE_QUANTIFIER = re.compile(r"\{(?!\})(?P<low>[0-9]*)(?:,(?P<high>[0-9]*))?\}")

# A bound with more digits than this reads as this many nines. The engine
# refuses to compile a count that large, so all the guard needs of it is a
# number, without ``int()`` meeting its digit limit on thousands of them.
_MAX_BOUND_DIGITS = 18
_MAX_BOUND = 999_999_999_999_999_999


# Character sets.
#
# A matchable set is one of: ``None`` (matches anything), a ``frozenset`` of
# characters (positive), or ``("neg", frozenset)`` (everything except the set).
# The run analysis adds ``_NO_RUN`` for "no unbounded run here", which is not
# ANY: nothing overlaps it.
_CharSet = Any
_NO_RUN = "none"

# Representative finite sets for the common escape categories, enough to decide
# whether two quantified atoms can match a shared character.
_DIGITS = frozenset("0123456789")
_WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
# Whitespace is every character either dialect's ``\s`` takes: the decoder
# reads ``\s`` the ECMA way, which takes a ``U+FEFF`` Python's does not, so a
# literal one beside ``\s`` (``(\s\ufeff|\ufeff)+``) has to count as an overlap.
_SPACE = frozenset(
    " \t\n\r\f\v\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff"
) | frozenset(map(chr, range(0x2000, 0x200B)))
_ESCAPE_SETS = {"d": _DIGITS, "w": _WORD, "s": _SPACE}

# What ``\D``, ``\W`` and ``\S`` leave out. For ``\S`` that is only the
# whitespace both dialects agree on: each one's ``\S`` takes the characters
# only the other calls whitespace (ECMA's ``\S`` takes ``\x85``), so leaving
# those out of the overlap would miss ``(\S\x85|\x85)+``.
_SPACE_IN_BOTH = _SPACE - frozenset("\x1c\x1d\x1e\x1f\x85\ufeff")
_NEGATED_ESCAPE_SETS = {
    "D": ("neg", _DIGITS),
    "W": ("neg", _WORD),
    "S": ("neg", _SPACE_IN_BOTH),
}


def _overlaps(left: _CharSet, right: _CharSet) -> bool:
    """Return whether two matchable sets can both match a shared character."""
    if left is None or right is None:
        return True
    left_neg = isinstance(left, tuple)
    right_neg = isinstance(right, tuple)
    left_set = left[1] if left_neg else left
    right_set = right[1] if right_neg else right
    if not left_neg and not right_neg:
        return bool(left_set & right_set)
    if left_neg and right_neg:
        # Two complements over a large alphabet always share characters.
        return True
    positive, negated = (right_set, left_set) if left_neg else (left_set, right_set)
    # A member longer than one character is an upper-case spelling kept as a
    # token (see ``_other_cases``): no character, so nothing a complement takes.
    return any(len(char) == 1 for char in positive - negated)


def _union(left: _CharSet, right: _CharSet) -> _CharSet:
    """Union two exposures; a complement or ANY on either side widens to ANY."""
    if left == _NO_RUN:
        return right
    if right == _NO_RUN:
        return left
    if left is None or right is None or isinstance(left, tuple | str):
        return None
    if isinstance(right, tuple | str):
        return None

    # Capped like a class, so a pattern of thousands of distinct ``x*`` atoms
    # cannot make every step copy an ever larger exposure.
    union = left | right
    return union if len(union) < _MAX_CLASS_SIZE else None


def _run_overlaps(exposure: _CharSet, chars: _CharSet) -> bool:
    """Whether an exposed run and a set of characters can share a character."""
    if _NO_RUN in (exposure, chars):
        return False
    return _overlaps(exposure, chars)


def _set_matches(chars: _CharSet, char: str) -> bool:
    """Return whether one matchable set matches ``char``."""
    if chars is None:
        return True
    if isinstance(chars, tuple):
        return char not in chars[1]
    return char in chars


def _shared_character_exists(sets: list[_CharSet]) -> bool:
    """Return whether a single character is matched by every set.

    ``None`` is ANY and matches everything; a ``("neg", set)`` matches everything
    outside the set. With no positive set in play a shared character always exists
    over a large alphabet, so only the positive sets need scanning, and only the
    smallest one at that.
    """
    positives = [chars for chars in sets if isinstance(chars, frozenset)]
    if not positives:
        return True

    smallest = min(positives, key=len)
    return any(all(_set_matches(chars, char) for chars in sets) for char in smallest)


def _class_set(body: str) -> _CharSet:
    r"""Best-effort matchable set for a ``[...]`` class body, or ANY if unsure.

    A range is never materialized past ``_MAX_CLASS_SIZE`` codepoints: a crafted
    class like ``[ -\\U0010ffff]`` would otherwise expand into a million-element
    set and turn the guard into the denial of service it exists to prevent. An
    oversized class is treated as ANY (``None``), which is conservative.
    """
    negated = body.startswith("^")
    chars = body[1:] if negated else body

    collected: set[str] = set()
    index = 0
    while index < len(chars):
        member, index = _class_member(chars, index, negated=negated)
        if member is None:
            return None

        if isinstance(member, frozenset):
            collected.update(member)
        elif chars.startswith("-", index) and index + 1 < len(chars):
            end, index = _class_member(chars, index + 1, negated=negated)
            if not isinstance(end, str):
                return None  # A range up to an escape: not one to reason about.

            if member <= end:
                if ord(end) - ord(member) >= _MAX_CLASS_SIZE:
                    return None  # An enormous range: treat as ANY, do not expand it.
                collected.update(map(chr, range(ord(member), ord(end) + 1)))
        else:
            collected.add(member)

        if len(collected) >= _MAX_CLASS_SIZE:
            return None  # Many ranges adding up: still cap the work.

    frozen = frozenset(collected)
    return ("neg", frozen) if negated else frozen


def _class_member(
    chars: str, index: int, *, negated: bool
) -> tuple[str | frozenset[str] | None, int]:
    r"""Read one member of a class body; return it and the index past it.

    A member is a character, the set of ``\d``, ``\w`` or ``\s``, or ``None``
    for an escape this does not read (``\D``, ``\b``, ``\n``), which makes the
    whole class ANY. The email pattern's ``[\w.-]`` is why the three are read:
    as ANY it would take the ``@`` that pins the split. In a ``negated`` class
    ``\s`` leaves out only the whitespace both dialects agree on, as ``\S``
    does (see ``_SPACE_IN_BOTH``).
    """
    char = chars[index]
    if char != "\\":
        return char, index + 1

    escaped = chars[index + 1 : index + 2]
    if escaped == "s" and negated:
        return _SPACE_IN_BOTH, index + 2
    if escaped in _ESCAPE_SETS:
        return _ESCAPE_SETS[escaped], index + 2
    if escaped and not escaped.isalnum():
        return escaped, index + 2  # Escaped punctuation is that character.
    return None, index + 2


class _Quantifier(NamedTuple):
    """What the checks ask of a quantifier, answered once when it is read."""

    allows_zero: bool  # the item may match nothing (``*``, ``?``, ``{0,3}``)
    unbounded: bool  # no upper bound (``*``, ``+``, ``{2,}``)
    repeats: bool  # can repeat two or more times (``+``, ``{2}``, ``{1,3}``)
    variable: bool  # spans more than one count (``?``, ``{1,3}``, not ``{3}``)
    low: int = 1  # the fewest copies
    high: int | None = 1  # the most copies, ``None`` when unbounded


# A quantifier that changes nothing: what an item without one carries.
_INERT = _Quantifier(allows_zero=False, unbounded=False, repeats=False, variable=False)
_SYMBOL_QUANTIFIERS = {
    "*": _Quantifier(
        allows_zero=True, unbounded=True, repeats=True, variable=True, low=0, high=None
    ),
    "+": _Quantifier(
        allows_zero=False, unbounded=True, repeats=True, variable=True, high=None
    ),
    "?": _Quantifier(
        allows_zero=True, unbounded=False, repeats=False, variable=True, low=0
    ),
}
_QUANTIFIER_LEADS = frozenset("*+?{")

# The atoms with syntax of their own; any other character is a plain literal.
_ATOM_SYNTAX = frozenset("\\[.")


class _Anchor(NamedTuple):
    r"""A zero-width ``^``, ``$`` or escape like ``\b``: transparent to every run."""

    char: str


_ANCHORS = {"^": _Anchor("^"), "$": _Anchor("$")}

# The escapes that assert rather than consume. Read as characters, they would
# look like a mandatory atom that breaks a run, so ``(a+\B)+`` would pass.
# ``\A`` and ``\Z`` are Python spellings, but Python compiles them all the same.
_ZERO_WIDTH_ESCAPES = {
    escaped: _Anchor("\\" + escaped) for escaped in ("b", "B", "A", "Z")
}

# A word boundary holds at one place in a run of word characters (its end), so
# between two runs it pins the split as a mandatory atom would: ``^\w+\b.*$``
# is linear. ``\B`` holds everywhere inside such a run, so it pins nothing.
_WORD_BOUNDARY = _ZERO_WIDTH_ESCAPES["b"]


class _Atom(NamedTuple):
    """One character-consuming atom: a literal, an escape, a class, or ``.``."""

    chars: _CharSet
    # The first source character, which tells a stray ``*`` or ``|`` read as a
    # literal apart from the characters it matches.
    lead: str
    repeat: _Quantifier  # ``_INERT`` when the atom has no quantifier
    quantified: bool


class _Group(NamedTuple):
    """A parenthesized group; its body is read only when first asked for."""

    reader: _Reader
    start: int  # where the body starts, past any ``?:``-style modifier
    end: int
    lookaround: bool
    repeat: _Quantifier  # ``_INERT`` when the group has no quantifier

    @property
    def body(self) -> _Body:
        """The group's alternatives."""
        return self.reader.body(self.start, self.end)


def _copies(count: int | None) -> int:
    """Return how many copies a bound asks for; one when it is zero or open."""
    return count if count is not None and count > 0 else 1


def _bound(digits: str) -> int:
    """Return the number a brace bound spells, capped at ``_MAX_BOUND_DIGITS`` digits."""
    digits = digits.lstrip("0")
    if len(digits) > _MAX_BOUND_DIGITS:
        return _MAX_BOUND
    return int(digits) if digits else 0


def _brace(brace: re.Match[str]) -> _Quantifier:
    """Return the quantifier a brace spells, matched by ``_BRACE_QUANTIFIER``.

    ``{2,}`` and ``{,}`` are unbounded; ``{2}`` and ``{1,3}`` repeat; a lower
    bound that is empty or zero allows zero.
    """
    low_digits: str = brace["low"]
    high_digits: str | None = brace["high"]
    low = _bound(low_digits)
    if high_digits is None:
        return _Quantifier(
            allows_zero=low == 0,
            unbounded=False,
            repeats=low >= _MIN_DANGEROUS_REPEAT,
            variable=False,
            low=low,
            high=low,
        )

    if not high_digits:
        return _Quantifier(
            allows_zero=low == 0,
            unbounded=True,
            repeats=True,
            variable=True,
            low=low,
            high=None,
        )

    high = _bound(high_digits)
    return _Quantifier(
        allows_zero=low == 0,
        unbounded=False,
        repeats=high >= _MIN_DANGEROUS_REPEAT,
        variable=high > low,
        low=low,
        # The engine refuses a lower bound above the upper one; read it as the
        # fixed count it is closest to.
        high=max(low, high),
    )


class _Capture(NamedTuple):
    """A capturing group that always matches exactly one character."""

    closer: int  # where the group closes: a reference before that sees nothing
    chars: _CharSet


_Item = _Anchor | _Atom | _Group
_Sequence = tuple[_Item, ...]
_Body = tuple[_Sequence, ...]


class _PatternTooComplexError(Exception):
    """Raised when reading a pattern would exceed its item budget."""


class _Reader:
    """Read a pattern into the tree: the one place that knows regex syntax.

    Two walks read the syntax here: the *structural* one (``_closing_paren``,
    ``_alternatives``, ``repeated_groups``) and the *atom* reader
    (``_sequence``). Both skip escapes and close a class at its first unescaped
    ``]``, as the engine does.
    """

    def __init__(self, pattern: str) -> None:
        """Prepare to read ``pattern``; nothing is parsed yet."""
        self.pattern = pattern
        self._bodies: dict[tuple[int, int], _Body] = {}
        # The ``)`` closing the ``(`` at a position, or ``None`` when it never
        # closes; shared by every walk, so nested groups are matched once.
        self._closers: dict[int, int | None] = {}
        self._positions: dict[str, list[int]] = {}
        # Every ``]`` no backslash escapes, indexed the first time a class
        # holds an escaped one.
        self._class_closers: list[int] | None = None
        self._literals: dict[str, frozenset[str]] = {}
        # Classes by their source text, so a repeated ``[a-z]`` is one set,
        # and the expansion budget left for distinct ones.
        self._classes: dict[str, _CharSet] = {}
        self._expansion_left = _MAX_EXPANDED_CHARS
        self._items_left = max(_ITEMS_PER_CHAR * len(pattern), _MIN_ITEM_BUDGET)
        steps = max(_STEPS_PER_CHAR * len(pattern), _MIN_STEP_BUDGET)
        self._steps_left = min(steps, _MAX_STEP_BUDGET)
        # Under ``(?i)`` an ``a`` and an ``A`` are one character to the engine,
        # so ``(?i)(a|A)+`` is as ambiguous as ``(a|a)+``. Any flag group that
        # names ``i`` folds the whole pattern: wider sets are conservative.
        self._ignore_case = _opens_group_with(pattern, _IGNORE_CASE_FLAG)
        # The capturing groups a backreference names: where each opens, found
        # in one walk, and the ones already read as one character wide or not.
        self._capture_opened: list[int] | None = None
        self._captures: dict[int, _Capture | None] = {}

    def _find(self, char: str, start: int, end: int) -> int:
        """Return the first ``char`` in ``[start, end)``, or ``-1``.

        A long pattern indexes the positions of ``char`` once, so thousands of
        unclosed ``[`` cannot make every one of them rescan to the end. A short
        one just searches, which is cheaper than building the index.
        """
        if len(self.pattern) <= _DIRECT_SEARCH_LIMIT:
            return self.pattern.find(char, start, end)

        positions = self._positions.get(char)
        if positions is None:
            positions = []
            found = self.pattern.find(char)
            while found != -1:
                positions.append(found)
                found = self.pattern.find(char, found + 1)
            self._positions[char] = positions

        slot = bisect_left(positions, start)
        if slot < len(positions) and positions[slot] < end:
            return positions[slot]
        return -1

    def _class_close(self, start: int, end: int) -> int:
        r"""Return the ``]`` that closes a class whose body starts at ``start``, or ``-1``.

        An escaped ``]`` is a member of the class, not its end: read as the end,
        ``(x[\]x]*)+`` would lose the run over ``x`` that makes it ambiguous.
        """
        close = self._find("]", start, end)
        if close <= start or self.pattern[close - 1] != "\\":
            return close

        # A backslash sits before it, which may itself be an escaped one. Walk
        # the pattern once, escape by escape, so a pattern full of escaped
        # brackets does not rescan them for every class it opens.
        closers = self._class_closers
        if closers is None:
            closers = self._class_closers = [
                found.start(1)
                for found in _ESCAPE_OR_CLASS_CLOSE.finditer(self.pattern)
                if found[1]
            ]

        slot = bisect_left(closers, start)
        if slot < len(closers) and closers[slot] < end:
            return closers[slot]
        return -1

    def body(self, start: int, end: int) -> _Body:
        """Return the alternatives of the range ``[start, end)``, read once."""
        key = (start, end)
        body = self._bodies.get(key)
        if body is None:
            sequences = []
            for begin, finish in self._alternatives(start, end):
                sequence = self._sequence(begin, finish)
                self._items_left -= len(sequence)
                if self._items_left < 0:
                    raise _PatternTooComplexError
                sequences.append(sequence)
            body = self._bodies[key] = tuple(sequences)
        return body

    def spend(self) -> None:
        """Charge the ambiguity search a step; past its budget the pattern is refused."""
        self._steps_left -= 1
        if self._steps_left < 0:
            raise _PatternTooComplexError

    def forget(self) -> None:
        """Drop the parsed bodies, which hold groups pointing back at this reader."""
        self._bodies.clear()

    def _closing_paren(self, opened: int) -> int | None:
        """Return the ``)`` that closes the ``(`` at ``opened``, or ``None``."""
        closers = self._closers
        if opened in closers:
            return closers[opened]

        pattern = self.pattern
        stack = [opened]
        index = opened + 1
        in_class = False
        while index < len(pattern):
            char = pattern[index]
            if char == "\\":
                index += 2
                continue
            if in_class:
                in_class = char != "]"
            elif char == "[":
                in_class = True
            elif char == "(":
                if index in closers:
                    known = closers[index]
                    if known is None:
                        break  # A group that never closes leaves this one open too.
                    index = known + 1
                    continue
                stack.append(index)
            elif char == ")":
                closers[stack.pop()] = index
                if not stack:
                    return index
            index += 1

        for still_open in stack:
            closers[still_open] = None
        return None

    def _group_end(self, opened: int, end: int) -> int:
        """Return the index just past the group opening at ``opened``.

        A group left open runs to ``end``; one past it when a lone backslash
        there swallows the boundary, as a walk that skips two characters per
        escape would.
        """
        closer = self._closing_paren(opened)
        if closer is not None and closer < end:
            return closer + 1

        backslashes = 0
        while (
            end - 1 - backslashes > opened
            and self.pattern[end - 1 - backslashes] == "\\"
        ):
            backslashes += 1
        return end + 1 if backslashes % 2 else end

    def _alternatives(self, start: int, end: int) -> list[tuple[int, int]]:
        """Split ``[start, end)`` on the ``|`` that sit at its own nesting level.

        A stray ``)`` takes the depth below zero, where a following ``(`` can
        bring it back to zero inside that group and split there.
        """
        pattern = self.pattern
        spans = []
        depth = 0
        in_class = False
        begin = start
        index = start
        while index < end:
            char = pattern[index]
            if char == "\\":
                index += 2
                continue
            if in_class:
                in_class = char != "]"
            elif char == "[":
                in_class = True
            elif char == "(" and depth >= 0:
                closer = self._closing_paren(index)
                if closer is None or closer >= end:
                    break  # Open to the end: no further bar sits at this level.
                index = closer + 1
                continue
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "|" and depth == 0:
                spans.append((begin, index))
                begin = index + 1
            index += 1

        spans.append((begin, end))
        return spans

    def _strip_modifier(self, start: int, end: int) -> int:
        """Return where a group body starts past ``?:``, ``?i:``, ``?P<n>`` and friends."""
        pattern = self.pattern
        if not pattern.startswith("?", start, end):
            return start
        if pattern.startswith("?P<", start, end):
            close = self._find(">", start, end)
            return close + 1 if close != -1 else start
        if pattern.startswith(("?<=", "?<!"), start, end):
            return start + 3
        if pattern.startswith(("?=", "?!"), start, end):
            return start + 2
        colon = self._find(":", start, end)
        return colon + 1 if colon != -1 else start

    def _sequence(self, start: int, end: int) -> _Sequence:
        """Read one alternative ``[start, end)`` into its items."""
        pattern = self.pattern
        literals = self._literals
        items: list[_Item] = []
        index = start
        while index < end:
            char = pattern[index]
            if char in "^$":
                items.append(_ANCHORS[char])
                index += 1
                continue

            if char == "(":
                group, index = self._group(index, end)
                items.append(group)
                continue

            if char == "\\" and index + 1 < end:
                anchor = _ZERO_WIDTH_ESCAPES.get(pattern[index + 1])
                if anchor is not None:
                    items.append(anchor)
                    index += 2
                    continue

            if char == "\\":
                reference = _BACKREFERENCE.match(pattern, index, end)
                if reference is not None:
                    index = self._backreference(items, reference, end)
                    continue

            if char in _ATOM_SYNTAX:
                chars, index = self._atom(index, end)
            else:
                # A plain literal, by far the most common atom, read inline.
                chars = literals.get(char)
                if chars is None:
                    chars = literals[char] = self._cased(frozenset(char))
                index += 1

            if index < end and pattern[index] in _QUANTIFIER_LEADS:
                quantifier, index = self._quantifier(index, end)
            else:
                quantifier = None

            # A ``{`` that is no quantifier leaves the atom bare, and is read
            # as a literal on the next round.
            items.append(
                _Atom(chars, char, quantifier or _INERT, quantified=bool(quantifier))
            )

        return tuple(items)

    def _backreference(
        self, items: list[_Item], reference: re.Match[str], end: int
    ) -> int:
        r"""Read the backreference matched as ``reference``; return the next index.

        It repeats whatever its group matched. A group that always matches one
        character (the quote in ``(["'])\w+\1``) makes it one character from
        that group's set. Any other may hold no character, one, or many
        (``(ab)\1`` reads ``abab``), so it stands for a run of anything, which
        holds every string it could take; a quantifier on it adds nothing.
        """
        quantifier, after = self._quantifier(reference.end(), end)

        captured = self._one_character_capture(int(reference["number"]))
        if captured is not None and captured.closer < reference.start():
            repeat = quantifier or _INERT
            atom = _Atom(captured.chars, "\\", repeat, quantified=bool(quantifier))
        else:
            atom = _Atom(None, "\\", _SYMBOL_QUANTIFIERS["*"], quantified=True)

        items.append(atom)
        return after

    def _one_character_capture(self, number: int) -> _Capture | None:
        """Return capturing group ``number`` if it always matches one character."""
        if number not in self._captures:
            self._captures[number] = self._read_one_character_capture(number)

        return self._captures[number]

    def _read_one_character_capture(self, number: int) -> _Capture | None:
        """Read capturing group ``number``; ``None`` unless it is one character wide."""
        opened = self._capture_openings()
        if number > len(opened):
            return None

        closer = self._closing_paren(opened[number - 1])
        if closer is None:
            return None

        start = self._strip_modifier(opened[number - 1] + 1, closer)
        if not _ONE_CHARACTER_BODY.fullmatch(self.pattern, start, closer):
            return None

        chars: _CharSet = _NO_RUN
        for sequence in self.body(start, closer):
            for atom_chars in [
                item.chars for item in sequence if isinstance(item, _Atom)
            ]:
                chars = _union(chars, atom_chars)

        return _Capture(closer, chars)

    def _capture_openings(self) -> list[int]:
        """Return where each capturing group opens, in the order they are numbered."""
        if self._capture_opened is None:
            pattern = self.pattern
            opened = []
            index = 0
            while index < len(pattern):
                char = pattern[index]
                if char == "\\":
                    index += 2
                elif char == "[":
                    index = _past_class(pattern, index)
                else:
                    if char == "(" and _CAPTURING_GROUP.match(pattern, index):
                        opened.append(index)
                    index += 1

            self._capture_opened = opened

        return self._capture_opened

    def _group(self, opened: int, end: int) -> tuple[_Group, int]:
        """Read the group opening at ``opened``; return it and the next index."""
        after = self._group_end(opened, end)
        inner_end = max(after - 1, opened + 1)
        quantifier, next_index = self._quantifier(after, end)
        start = self._strip_modifier(opened + 1, inner_end)
        lookaround = self.pattern.startswith(
            _LOOKAROUND_PREFIXES, opened + 1, inner_end
        )
        group = _Group(self, start, inner_end, lookaround, quantifier or _INERT)
        return group, next_index

    def _atom(self, index: int, end: int) -> tuple[_CharSet, int]:  # noqa: PLR0911
        r"""Read the escape, class or ``.`` at ``index``; return its set and the next index.

        ``None`` (ANY) stands for an atom this heuristic does not analyze (a
        backreference, an unknown escape), which is conservative: ANY overlaps
        everything. The zero-width escapes never get here (see ``_sequence``).
        A class ends at its first ``]`` that no backslash escapes.
        """
        pattern = self.pattern
        char = pattern[index]
        if char == "\\":
            if index + 1 >= end:
                return frozenset({"\\"}), index + 1
            escaped = pattern[index + 1]
            if escaped in _ESCAPE_SETS:
                return _ESCAPE_SETS[escaped], index + 2
            if escaped in _NEGATED_ESCAPE_SETS:
                return _NEGATED_ESCAPE_SETS[escaped], index + 2
            if escaped.isalnum():
                return self._long_escape(index, end)
            # An escaped literal like \. or \+.
            return self._cased(frozenset({escaped})), index + 2

        if char == "[":
            close = self._class_close(index + 1, end)
            if close == -1:
                return frozenset({"["}), index + 1
            return self._class(pattern[index + 1 : close]), close + 1

        return None, index + 1  # The ``.`` wildcard.

    def _class(self, body: str) -> _CharSet:
        """Return the set of a class body, shared and within the expansion budget."""
        if body in self._classes:
            return self._classes[body]

        chars = _class_set(body) if self._expansion_left > 0 else None
        if chars is not None:
            self._expansion_left -= len(chars[1] if isinstance(chars, tuple) else chars)
        chars = self._classes[body] = self._cased(chars)
        return chars

    def _long_escape(self, index: int, end: int) -> tuple[_CharSet, int]:
        r"""Read the letter or digit escape at ``index``, whole.

        An escape that spells one character by its number (``\x61``, ``\u0061``,
        ``\141``) is that character, so ``(ab|\x61b)+`` reads as the two equal
        alternatives it is. Any other one is ANY, and takes the digits or the
        ``{...}`` that belong to it along, so they are not read as atoms.
        """
        pattern = self.pattern
        match = _NUMBERED_ESCAPE.match(pattern, index, end)
        if match is None:
            return None, index + 2

        hexadecimal = match["hex2"] or match["hex4"] or match["hex8"]
        octal = match["octal"]
        if hexadecimal is None and octal is None:
            return None, match.end()

        number = int(hexadecimal, 16) if hexadecimal else int(octal, 8)
        if number > sys.maxunicode:
            return None, match.end()

        return self._cased(frozenset(chr(number))), match.end()

    def _cased(self, chars: _CharSet) -> _CharSet:
        """Widen a positive set by the other case of each member, under ``(?i)``.

        A negated set is left as it is: under ``(?i)`` it would leave out the
        other case too, so as written it matches more, which is conservative.

        ``re`` pairs characters by its own tables, which ``str.lower`` and
        ``str.upper`` do not spell out one to one: the dotted capital I
        lower-cases to two code points and still matches ``i``. Applied twice
        over, ``_other_cases`` gives any two characters ``re`` treats as equal
        a member in common, and no two it keeps apart (``ß`` and ``s``).
        """
        if not self._ignore_case or not isinstance(chars, frozenset):
            return chars

        return _other_cases(_other_cases(chars))

    def _quantifier(self, index: int, end: int) -> tuple[_Quantifier | None, int]:
        """Read the quantifier at ``index`` (with any lazy or possessive suffix).

        A ``{`` counts only when the engine reads it as a quantifier. Any other
        one is a literal that is left where it is, for the caller to read as
        the next atom: taken for a quantifier, it would hide whatever follows
        it up to a ``}`` (``(x{a*a*}y)+``) or the repeat written on the brace
        itself (``({{*)*``).
        """
        if index >= end:
            return None, index

        char = self.pattern[index]
        if char in _SYMBOL_QUANTIFIERS:
            quantifier, after = _SYMBOL_QUANTIFIERS[char], index + 1
        elif char == "{":
            brace = _BRACE_QUANTIFIER.match(self.pattern, index, end)
            if brace is None:
                return None, index
            quantifier, after = _brace(brace), brace.end()
        else:
            return None, index

        if after < end and self.pattern[after] in "?+":
            after += 1
        return quantifier, after

    def _brace_is_unbounded(self, opened: int) -> bool:
        """Whether the brace at ``opened`` is a quantifier without an upper bound."""
        brace = _BRACE_QUANTIFIER.match(self.pattern, opened)
        return brace is not None and brace["high"] == ""

    def repeated_groups(self) -> Iterator[tuple[_Body, bool, _Quantifier]]:
        """Yield every group quantified to repeat, whether it holds a repeat, and how.

        This walks the pattern's structure (not the atoms), matching each ``)``
        to its ``(``. A group "holds a repeat" when its body has an unbounded
        quantifier or a repeated group at any depth: an unquantified group is
        transparent, so its content counts for its parent (``((a+))*``). A
        stray ``)`` closes an empty body, which is nullable.
        """
        pattern = self.pattern
        length = len(pattern)
        stack: list[list[Any]] = []  # [open index, holds a repeat]
        index = 0
        in_class = False
        while index < length:
            char = pattern[index]
            if char == "\\":
                index += 2
                continue
            if in_class:
                in_class = char != "]"
            elif char == "[":
                in_class = True
            elif char == "(":
                stack.append([index, False])
            elif char == ")":
                if stack:
                    opened, holds_repeat = stack.pop()
                    self._closers[opened] = index
                else:
                    opened, holds_repeat = index, False

                read, _ = self._quantifier(index + 1, length)
                quantifier = read or _INERT
                repeats = quantifier.repeats
                if repeats:
                    body_start = self._strip_modifier(opened + 1, index)
                    yield self.body(body_start, index), holds_repeat, quantifier
                if stack:
                    stack[-1][1] = stack[-1][1] or repeats or holds_repeat
            elif stack and not stack[-1][1]:
                stack[-1][1] = char in "*+" or (
                    char == "{" and self._brace_is_unbounded(index)
                )
            index += 1

        for still_open, _ in stack:
            self._closers[still_open] = None


# The folds.


def _opens_group_with(pattern: str, syntax: re.Pattern[str]) -> bool:
    """Whether the pattern opens a group that starts as ``syntax`` reads.

    Only a parenthesis that opens a group counts: an escaped one is a literal,
    and so is one inside a character class (``[(?#)]`` matches punctuation).
    """
    index = 0
    end = len(pattern)
    while index < end:
        char = pattern[index]
        if char == "\\":
            index += 2
        elif char == "[":
            index = _past_class(pattern, index)
        elif char == "(" and syntax.match(pattern, index):
            return True
        else:
            index += 1

    return False


def _past_class(pattern: str, opened: int) -> int:
    """Return the index past the character class that opens at ``opened``.

    A ``]`` right after the opening (or after its ``^``) is a member, not the
    end. An unterminated class runs to the end of the pattern.
    """
    index = opened + 1
    if pattern.startswith("^", index):
        index += 1
    if pattern.startswith("]", index):
        index += 1

    end = len(pattern)
    while index < end and pattern[index] != "]":
        index += 2 if pattern[index] == "\\" else 1

    return index + 1


def is_catastrophic(pattern: str) -> bool:
    """Return whether ``pattern`` has a known catastrophic-backtracking shape.

    Two families: a repeated group that can match the same input more than one
    way (nesting, a nullable body, overlapping alternatives), and unbounded
    quantifiers on overlapping character sets, adjacent or chained past the
    separators they could take themselves. Syntax the analysis does not read
    (``(?#...)``, ``(?(1)...)``, ``(?P=name)``, ``(?>...)``, ``(?x)``, ``(?u:...)``) is
    refused outright.
    """
    if _opens_group_with(pattern, _UNREAD_SYNTAX):
        return True

    reader = _Reader(pattern)
    try:
        return _check(reader)
    except _PatternTooComplexError:
        return True  # Too costly to analyze: refuse it, as the depth caps do.
    finally:
        # Every group points back at the reader that cached it, a cycle only
        # the cyclic collector reclaims. Dropping the cache breaks it now.
        reader.forget()


def _check(reader: _Reader) -> bool:
    """Run both families of checks over a pattern's tree."""
    pattern = reader.pattern
    alternatives = reader.body(0, len(pattern))
    if any(_scan(sequence, 0)[0] for sequence in alternatives):
        return True

    if any(_too_many_separated_runs(sequence) for sequence in alternatives):
        return True

    # A repeat of 2+ (``+``, ``*``, ``{2,}``, ``{2}``, ``{,3}`` ...) drives
    # backtracking; a fixed ``{15}`` on an unbounded body is just as
    # exponential as ``+``, so it counts too. A repeat inside the body only
    # blows up when a run can span the iteration seam (``(a+)+``); a mandatory
    # disjoint lead-in (``(?:[._-][a-z0-9]+)*``) keeps every seam unambiguous.
    # The quick shape checks go first; the ambiguity search, which sees
    # through inner groups, optional parts and bounded repeats, runs last.
    allowed_paths = 1
    for body, holds_repeat, repeat in reader.repeated_groups():
        if _is_ambiguous(body) or (holds_repeat and _repeat_boundary_merges(body)):
            return True

        few_paths = _few_paths(body, repeat)
        few_iterations = few_paths is not None
        if _matches_two_ways(reader, body, few_iterations=few_iterations):
            return True

        # A short repeat that passed on its allowance spends from one budget
        # for the whole pattern: ten of them in a row multiply like one long
        # repeat (``((a|a)){4}((a|a)){4}...``).
        if few_paths is not None and _matches_two_ways(
            reader, body, few_iterations=False
        ):
            allowed_paths *= few_paths
            if allowed_paths > _MAX_ALLOWED_PATHS:
                return True

    return _unrepeated_groups_overspend(reader, alternatives, allowed_paths)


def _unrepeated_groups_overspend(
    reader: _Reader, body: _Body, allowed_paths: int
) -> bool:
    """Whether the groups no repeat holds take the pattern past its paths.

    A group written out twenty times costs what one repeated twenty times
    does, so these spend from the budget the short repeats left. Counting them
    by shape is cheap and most patterns pass on that; the search that tells
    which of them really match two ways only runs for the rest.
    """
    by_shape = _unrepeated_paths(reader, body, 0, search=False)
    if allowed_paths * by_shape <= _MAX_ALLOWED_PATHS:
        return False

    found = _unrepeated_paths(reader, body, 0, search=True)
    return allowed_paths * found > _MAX_ALLOWED_PATHS


def _unrepeated_paths(reader: _Reader, body: _Body, depth: int, *, search: bool) -> int:
    """Return the paths through the ambiguous groups of ``body`` no repeat holds.

    Groups that match one string two ways double the engine's work, and side by
    side they multiply (``(?:a|a)(?:a|a)...``), as do lookarounds that may be
    skipped (``(?=a)?(?=a)?...``). A repeated group is left to the checks that
    judge its repeat, and groups with one way through are free, however many
    optional parts they have. Alternatives do not multiply, so the costliest
    one counts. Without ``search`` every group counts as ambiguous, which is
    the most the search could find.
    """
    if depth >= _MAX_GROUP_DEPTH:
        return _MAX_ALLOWED_PATHS + 1  # Too nested to follow: fail closed.

    most = 1
    for sequence in body:
        paths = 1
        for stretch in _group_stretches(sequence):
            paths *= _stretch_paths(reader, stretch, depth, search=search)
            if paths > _MAX_ALLOWED_PATHS:
                return paths

        most = max(most, paths)

    return most


def _group_stretches(sequence: _Sequence) -> Iterator[list[_Group]]:
    """Yield each run of groups in ``sequence`` with no repeat and no atom between.

    Groups that touch are judged together: neither ``(?:a|ab)`` nor ``(?:b|)``
    matches anything two ways, the pair of them does. An atom between two
    groups ends the stretch, and so does a repeated group. Anchors and
    lookarounds consume nothing, so the groups around them still touch, and a
    lookaround is part of the stretch whatever its count.
    """
    stretch: list[_Group] = []
    for item in sequence:
        if isinstance(item, _Anchor):
            continue

        if isinstance(item, _Group) and (item.lookaround or not item.repeat.repeats):
            stretch.append(item)
            continue

        if stretch:
            yield stretch
            stretch = []

    if stretch:
        yield stretch


def _stretch_paths(
    reader: _Reader, stretch: list[_Group], depth: int, *, search: bool
) -> int:
    """Return the paths through one stretch of groups (see ``_group_stretches``)."""
    consuming = [group for group in stretch if not group.lookaround]
    shapes = [_item_ways(group, depth, judged_repeats=True) for group in consuming]
    ambiguous = any(ways > 1 for ways in shapes) and (
        not search or _matches_once_two_ways(reader, consuming)
    )

    # A group also asks the groups inside it. Its own count stops at a cap, so
    # the inner ones may come to more (``((?:a|a)(?:a|a)...)``), and a group
    # with one way through may still hold a lookaround that has to be counted.
    paths = 1
    for group, ways in zip(consuming, shapes, strict=True):
        inner = _unrepeated_paths(reader, group.body, depth + 1, search=search)
        paths *= max(ways, inner) if ambiguous else inner
        if paths > _MAX_ALLOWED_PATHS:
            return paths  # Over the budget: no need to count the rest.

    # A lookaround's body runs as a pattern of its own. With an open count the
    # engine takes it or skips it, whatever the count allows (``(?=a){0,3}``).
    for group in stretch:
        if group.lookaround:
            paths *= 2 if group.repeat.variable else 1
            paths *= _unrepeated_paths(reader, group.body, depth + 1, search=search)
            if paths > _MAX_ALLOWED_PATHS:
                break

    return paths


def _matches_once_two_ways(reader: _Reader, groups: list[_Group]) -> bool:
    """Whether one pass over ``groups`` in a row can match an input two ways."""
    body: _Body = (tuple(groups),)
    if len(groups) == 1 and groups[0].repeat is _INERT:
        body = groups[0].body
        words = _literal_words(body)
        if words is not None:
            return len(set(words)) < len(words)

    try:
        return _matches_two_ways(reader, body, few_iterations=False, repeated=False)
    except _PatternTooComplexError:
        return True  # Too costly to tell: count the groups as their shape reads.


def _literal_words(body: _Body) -> list[tuple[str, ...]] | None:
    """Return the alternatives of ``body`` as words, if each is plain literals.

    A list of words (``(?:GET|POST|...)``) matches two ways only when a word
    is in it twice. Telling that here keeps a list of thousands away from the
    search, which would pair every word with every other.
    """
    words = []
    for sequence in body:
        word: list[str] = []
        for item in sequence:
            if not isinstance(item, _Atom) or item.repeat is not _INERT:
                return None

            chars = item.chars
            if not isinstance(chars, frozenset) or len(chars) != 1:
                return None

            word.extend(chars)

        words.append(tuple(word))

    return words


def _few_paths(body: _Body, repeat: _Quantifier) -> int | None:
    """Return the paths a short repeat of ``body`` has, if few enough to allow.

    Few iterations are not enough on their own: a body of twenty ``(a|a)`` in
    a row has a million ways through one iteration. So the ways one iteration
    could have, to the power of the iterations, must fit ``_MAX_FEW_PATHS``;
    ``None`` when they do not, or when the repeat is not a short one.
    """
    if repeat.high is None or repeat.high > _FEW_ITERATIONS:
        return None

    paths: int = _ways(body, 0) ** repeat.high
    return paths if paths <= _MAX_FEW_PATHS else None


def _ways(body: _Body, depth: int, *, judged_repeats: bool = False) -> int:
    """Return an upper bound on the ways a body can match one string.

    Counted from the shape alone, as if every alternative and every optional
    part overlapped: alternatives add up, a sequence multiplies, and a repeat
    multiplies once per copy and adds a way per count it may stop at. Capped
    just past ``_MAX_FEW_PATHS``, where the answer no longer matters; an
    unbounded repeat and a body nested too deep to follow count as that many.
    With ``judged_repeats`` the caller leaves repeats to the checks that judge
    them: an unbounded one counts as its fewest copies and a repeated group as
    one way, since its paths are already spent (see ``_check``).
    """
    if depth >= _MAX_GROUP_DEPTH:
        return _TOO_MANY_PATHS

    total = 0
    for sequence in body:
        ways = 1
        for item in sequence:
            if isinstance(item, _Anchor):
                continue

            ways *= _item_ways(item, depth, judged_repeats=judged_repeats)
            if ways >= _TOO_MANY_PATHS:
                return _TOO_MANY_PATHS

        total += ways
        if total >= _TOO_MANY_PATHS:
            return _TOO_MANY_PATHS

    return total


def _item_ways(
    item: _Atom | _Group, depth: int, *, judged_repeats: bool = False
) -> int:
    """Return an upper bound on the ways one quantified item can match a string."""
    if judged_repeats and isinstance(item, _Group) and item.repeat.repeats:
        return 1

    high = item.repeat.high
    if high is None:
        if not judged_repeats:
            return _TOO_MANY_PATHS

        high = max(item.repeat.low, 1)

    # One way per copy leaves only the count to choose (``a{0,3}``, ``a{64}``).
    # A lookaround is one way however its body reads, but the engine still
    # tries every count of it, each a way through nothing (``(?=a)?``).
    counts = high - item.repeat.low + 1
    once = 1
    if isinstance(item, _Group) and not item.lookaround:
        once = _ways(item.body, depth + 1, judged_repeats=judged_repeats)

    if once == 1:
        return min(counts, _TOO_MANY_PATHS)

    # Two ways or more per copy double with every copy: past this many copies
    # the answer is over the cap whatever the rest.
    if high >= _TOO_MANY_PATHS.bit_length():
        return _TOO_MANY_PATHS

    ways: int = counts * once**high
    return min(ways, _TOO_MANY_PATHS)


def _scan(sequence: _Sequence, depth: int) -> tuple[bool, _CharSet]:
    r"""Scan one alternative for overlapping runs; return (catastrophic, exposure).

    ``a+a+`` / ``\d+\d+`` / ``.*.*`` backtrack catastrophically; ``\w+\s+``
    and other disjoint pairs do not. Adjacency is tracked as *run exposure*:
    the set of an unbounded run that can sit at this point. So the pair is
    still seen through anything transparent between the two runs: a group
    boundary (``(a+)a+``), an optional atom (``a+b?a+``), or a zero-matching
    unbounded atom (``a*b*a*``). The exposure left at the end is what an
    enclosing group leaks to whatever follows it.
    """
    exposure: _CharSet = _NO_RUN
    for item in sequence:
        if isinstance(item, _Group):
            caught, exposure = _scan_group(item, exposure, depth)
            if caught:
                return True, None
            continue

        if isinstance(item, _Anchor):
            # Zero-width anchors are transparent to a run, but a word
            # boundary pins it (see ``_WORD_BOUNDARY``).
            if item == _WORD_BOUNDARY:
                exposure = _NO_RUN
            continue

        repeat = item.repeat
        if repeat.unbounded:
            if _run_overlaps(exposure, item.chars):
                return True, None
            # A zero-matching run (``*``) can vanish, so the prior run stays
            # exposed beside it; a mandatory run (``+``) replaces it.
            exposure = (
                _union(exposure, item.chars) if repeat.allows_zero else item.chars
            )
        elif not repeat.allows_zero:
            # A mandatory atom breaks adjacency, even one drawn from the same
            # set: ``X+cX+`` with ``c`` in ``X`` is polynomial, not exponential,
            # and it is the shape of the canonical email pattern
            # (``[\w.-]+\.[a-z]{2,}``). How many such runs may chain is
            # ``_too_many_separated_runs``'s call, not this one. An optional
            # atom, by contrast, is transparent.
            exposure = _NO_RUN

    return False, exposure


def _scan_group(group: _Group, exposure: _CharSet, depth: int) -> tuple[bool, _CharSet]:
    """Scan one group; return (catastrophic, the exposure past it).

    The body is scanned for internal overlaps, then the group is treated as
    one item whose leading and trailing runs meet the surrounding runs.
    """
    if depth + 1 >= _MAX_GROUP_DEPTH:
        return True, None  # Too nested to analyze: fail closed.

    if group.lookaround:
        # It consumes nothing, so it is transparent to the runs around it, but
        # the engine still backtracks through its body: ``(?=a+a+$)``.
        caught = any(_scan(sequence, depth + 1)[0] for sequence in group.body)
        return caught, exposure

    trailing: _CharSet = _NO_RUN
    for sequence in group.body:
        caught, ending = _scan(sequence, depth + 1)
        if caught:
            return True, None
        trailing = _union(trailing, ending)

    repeat = group.repeat
    if repeat.unbounded:
        return _repeated_group_outcome(group, exposure, depth)
    return _plain_group_outcome(group, trailing, exposure, depth)


def _repeated_group_outcome(
    group: _Group, exposure: _CharSet, depth: int
) -> tuple[bool, _CharSet]:
    """Judge an unbounded-quantified group against the surrounding runs.

    The repeat merges with a prior run only when an iteration can *start* with
    a character from that run (a mandatory disjoint lead-in keeps the seam
    unambiguous). After the group, the repeat is itself a run over its whole
    body charset: a second repeat drawing on the same characters
    (``(a[xy]b)+(a[xy]b)+``) splits the units between them ambiguously. A ``*``
    group can also vanish, keeping the prior run exposed beside it.
    """
    if _run_overlaps(exposure, _leading_chars(group.body, depth + 1)):
        return True, None

    charset = _body_charset(group.body, depth + 1)
    if group.repeat.allows_zero:
        return False, _union(exposure, charset)
    return False, charset


def _plain_group_outcome(
    group: _Group, trailing: _CharSet, exposure: _CharSet, depth: int
) -> tuple[bool, _CharSet]:
    """Judge a group without an unbounded quantifier against the surrounding runs.

    A prior run merges with an unbounded run at the group's *start*
    (``a+(a+b)``). Past the group, its trailing run becomes the exposure; a
    group that can match nothing (optional or nullable) is transparent, so the
    prior run stays exposed beside whatever the group adds.
    """
    leading: _CharSet = _NO_RUN
    for sequence in group.body:
        leading = _union(leading, _leading_run(sequence, depth + 1))
    if _run_overlaps(exposure, leading):
        return True, None

    transparent = group.repeat.allows_zero or _group_is_nullable(group, depth)
    if trailing != _NO_RUN:
        return False, _union(exposure, trailing) if transparent else trailing
    return False, exposure if transparent else _NO_RUN


def _other_cases(chars: frozenset[str]) -> frozenset[str]:
    """Add what ``re`` compares each member by when it ignores case.

    Two characters are equal to it when they lower-case to the same character
    or upper-case to the same text. The upper case of some is several
    characters (``ß`` gives ``SS``): that text joins the set whole, as a token
    two such characters share, and is no character anything else could match.
    """
    cased = set(chars)
    for char in chars:
        if len(char) == 1:
            cased.add(char.lower()[0])
            cased.add(char.upper())

    return frozenset(cased)


class _Run(NamedTuple):
    """One run a path may still be inside, and the chain that led up to it."""

    runs: int  # long runs in the chain, this one included
    chars: _CharSet  # what the run takes
    spread: int = 1  # ways the short bounded runs in the chain can split


class _Chain(NamedTuple):
    r"""The overlapping runs one path holds, separated only by shared atoms.

    A path can be inside several at once: past ``\w+a+`` a ``b`` ends the
    ``a+`` but not the ``\w+``, which still chains onto a ``\w+`` after it.
    """

    live: tuple[_Run, ...]  # every run that reaches this point
    longest: int  # the longest chain met anywhere so far, lookarounds included
    # The largest spread met anywhere so far, by the long runs in its chain.
    widest: tuple[int, ...] = (1, 1, 1, 1)


_NO_CHAIN = _Chain((), 0)


def _too_many_separated_runs(sequence: _Sequence) -> bool:
    r"""Whether one alternative chains more overlapping runs than is affordable.

    ``\w+c\w+c\w+$`` has no two runs side by side, so ``_scan`` lets it pass,
    but every ``c`` is one ``\w+`` could take, so the engine tries every way to
    place each separator: n^k work for k runs. See ``_MAX_SEPARATED_RUNS``.
    Short bounded runs chain the same way at a fixed cost each, which is
    ``_MAX_CHAINED_SPREAD``'s to cap. A search that is not anchored at the
    start pays either cost again from every position, so it gets less of both.
    """
    anchored = bool(sequence) and sequence[0] == _ANCHORS["^"]
    chain = _chain(sequence, _NO_CHAIN, 0)

    limit = _MAX_SEPARATED_RUNS + 1 if anchored else _MAX_SEPARATED_RUNS
    if chain.longest > limit:
        return True

    budgets = _MAX_CHAINED_SPREAD if anchored else _MAX_SEARCHED_CHAINED_SPREAD
    return any(
        spread > budget for spread, budget in zip(chain.widest, budgets, strict=True)
    )


def _chain(
    sequence: _Sequence, chain: _Chain, depth: int, *, enclosing: int = 0
) -> _Chain:
    """Follow ``chain`` through one alternative; return it past the end.

    ``enclosing`` is the number of runs a repeated group around the alternative
    already makes, itself included, which a lookaround in it needs to know (see
    ``_chain_group``). Zero outside such a group.
    """
    for item in sequence:
        if isinstance(item, _Anchor):
            continue

        if isinstance(item, _Group):
            chain = _chain_group(item, chain, depth, enclosing=enclosing)
        else:
            chain = _chain_atom(item, chain)

    return chain


def _chain_atom(atom: _Atom, chain: _Chain) -> _Chain:
    r"""Follow ``chain`` past one atom.

    A run the atom cannot be part of ends there, unless the atom may be absent.
    A run it can be part of carries on through it (``\w+`` through the ``c`` of
    ``\w+c\w+``), and a quantified atom is also a run of its own from here: a
    long one adds to the count, a short bounded one multiplies the spread.
    """
    repeat = atom.repeat
    is_long = _is_long_run(repeat)
    width = 1 if is_long else _copies(repeat.high) - repeat.low + 1

    live: list[_Run] = []
    for run in chain.live:
        if not _run_overlaps(run.chars, atom.chars):
            # A separator the run cannot take pins the split: the run ends.
            if repeat.allows_zero:
                live.append(run)
            continue

        # Past the cap the exact figure no longer matters, and a long chain
        # would otherwise multiply into a number of thousands of digits.
        spread = min(run.spread * width, _TOO_WIDE)
        live.append(run._replace(spread=spread))
        if is_long:
            live.append(_Run(run.runs + 1, atom.chars, spread))
        elif width > 1:
            live.append(_Run(run.runs, atom.chars, spread))

    # A chain's first run has nothing before it to split against.
    if is_long:
        live.append(_Run(1, atom.chars))
    elif width > 1:
        live.append(_Run(0, atom.chars))

    return _settle(live, chain.longest, chain.widest)


def _settle(live: list[_Run], longest: int, widest: tuple[int, ...]) -> _Chain:
    """Build a chain from ``live``, keeping one run per set of characters.

    Runs over the same characters end at the same separators, so only the
    worst of them matters. Past ``_MAX_LIVE_RUNS`` they all fold into one that
    takes what any of them does, which errs toward a longer chain.
    """
    worst: dict[_CharSet, _Run] = {}
    for run in live:
        known = worst.get(run.chars, run)
        worst[run.chars] = _Run(
            max(run.runs, known.runs), run.chars, max(run.spread, known.spread)
        )

    runs = tuple(worst.values())
    if len(runs) > _MAX_LIVE_RUNS:
        chars: _CharSet = _NO_RUN
        for run in runs:
            chars = _union(chars, run.chars)
        count = max(run.runs for run in runs)
        runs = (_Run(count, chars, max(run.spread for run in runs)),)

    spreads = list(widest)
    for run in runs:
        # Past the last entry the run count alone refuses the pattern.
        held = min(run.runs, len(spreads) - 1)
        spreads[held] = max(spreads[held], run.spread)

    return _Chain(runs, max([longest, *(run.runs for run in runs)]), tuple(spreads))


def _is_long_run(repeat: _Quantifier) -> bool:
    r"""Whether a quantifier makes a run long enough to chain: unbounded or nearly.

    A bound too large to spell out gives the engine as many places to split as
    no bound does, on any input shorter than it (``\w{1,100000}``).
    """
    return repeat.high is None or repeat.high > _MAX_SPELLED_REPEAT


def _chain_group(
    group: _Group, chain: _Chain, depth: int, *, enclosing: int = 0
) -> _Chain:
    """Follow ``chain`` through a group; a group that can vanish lets it pass."""
    if depth + 1 >= _MAX_GROUP_DEPTH:
        raise _PatternTooComplexError  # Too nested to follow: fail closed.

    if group.lookaround:
        # The engine runs the body wherever the lookaround is tried, so it
        # holds chains of its own, while the runs around it see through it.
        # A run before it retries the body at every place it could stop, so
        # the body's runs chain onto that one (``.*(?=\w+c\w+$)``). So does a
        # repeated group around it, once per iteration: that group is a run
        # of its own, over whatever its iterations take.
        entering = chain.live
        if enclosing:
            within = max([enclosing, *(run.runs for run in chain.live)])
            entering = (_Run(within, None),)

        seen = chain
        for sequence in group.body:
            seen = _chain(
                sequence,
                _Chain(entering, seen.longest, seen.widest),
                depth + 1,
                enclosing=enclosing,
            )
        return chain._replace(longest=seen.longest, widest=seen.widest)

    if _is_long_run(group.repeat):
        passed = _chain_repeated_group(group, chain, depth, enclosing)
    else:
        # A bounded repeat retries a lookaround in its body as an unbounded
        # one does. Even a short one counts: nested, a few short repeats
        # multiply into a long one (``(?:(?:...){4}){4}``).
        if group.repeat.repeats:
            enclosing = max(enclosing, _runs_with_group(group, chain, depth))

        passed = _merge_chains(
            [
                _chain(sequence, chain, depth + 1, enclosing=enclosing)
                for sequence in group.body
            ]
        )
        width = _copies(group.repeat.high) - group.repeat.low + 1
        if width > 1:
            passed = _spread_by_group(group, chain, passed, width, depth)

    if group.repeat.allows_zero:
        return _merge_chains([passed, chain])
    return passed


def _spread_by_group(
    group: _Group, chain: _Chain, passed: _Chain, width: int, depth: int
) -> _Chain:
    r"""Count a short bounded group as the short run it is (``(?:\w)?``).

    ``passed`` is the chain past one walk through the body. When an iteration
    can start on what a run before the group takes, how many iterations there
    are is one more thing to split, so every run that comes out carries the
    group's width in its spread. The group also starts a run of its own over
    whatever its body takes, as a short bounded atom does.
    """
    leading = _leading_chars(group.body, depth + 1)
    live = list(passed.live)
    if any(_run_overlaps(run.chars, leading) for run in chain.live):
        live = [run._replace(spread=min(run.spread * width, _TOO_WIDE)) for run in live]

    live.append(_Run(0, _body_charset(group.body, depth + 1)))
    return _settle(live, passed.longest, passed.widest)


def _runs_with_group(group: _Group, chain: _Chain, depth: int) -> int:
    """Return the runs in ``chain`` once a repeated group joins it as one more.

    The group extends a chain when an iteration can *start* on what its last
    run takes; otherwise it starts a chain of its own.
    """
    leading = _leading_chars(group.body, depth + 1)
    extended = [run.runs + 1 for run in chain.live if _run_overlaps(run.chars, leading)]
    return max(extended, default=1)


def _chain_repeated_group(
    group: _Group, chain: _Chain, depth: int, enclosing: int = 0
) -> _Chain:
    r"""Follow ``chain`` through a long-repeated group, which is one run of its own.

    It can stop after any iteration, which is one split point however many
    runs its body holds; a body whose iterations chain into each other is
    ambiguous, and the ambiguity search refuses that. So the group extends the
    chain when an iteration can *start* on what the last run takes, and past it
    a separator chains on when it could start another iteration or extend the
    body's trailing run: ``(?:[.-][a-z0-9]+)*\.`` chains, ``a+(?:-a+)*`` does
    not.
    """
    runs = _runs_with_group(group, chain, depth)
    fresh = _Chain((), chain.longest, chain.widest)
    # A lookaround in the body is retried by this group and by whatever
    # repeated group holds it in turn, so the larger count carries on.
    within = max(enclosing, runs)
    inner = _merge_chains(
        [
            _chain(sequence, fresh, depth + 1, enclosing=within)
            for sequence in group.body
        ]
    )

    leading = _leading_chars(group.body, depth + 1)
    chars = leading
    for run in inner.live:
        if run.runs:
            chars = _union(chars, run.chars)

    # The group's own run inherits the spread of the chain it extends. A run
    # that could take a whole iteration goes on through the group, as it does
    # through an atom it could take (``\w+`` through the ``(?:a)+`` of
    # ``\w+c(?:a)+b\w+``).
    extended = [run.spread for run in chain.live if _run_overlaps(run.chars, leading)]
    live = [_Run(runs, chars, max(extended, default=1))]
    live.extend(
        run for run in chain.live if _can_take(group.body, run.chars, depth + 1)
    )
    return _settle(live, max(inner.longest, runs), inner.widest)


def _can_take(body: _Body, chars: _CharSet, depth: int) -> bool:
    """Whether a run over ``chars`` could take one whole pass through ``body``.

    It can when some alternative holds nothing it must match that the run
    cannot: an item that may be absent, an anchor and a lookaround ask nothing.
    """
    if depth >= _MAX_GROUP_DEPTH:
        return True  # Too nested to follow: assume it can, conservatively.

    return any(_can_take_sequence(sequence, chars, depth) for sequence in body)


def _can_take_sequence(sequence: _Sequence, chars: _CharSet, depth: int) -> bool:
    """Whether a run over ``chars`` could take every item one alternative needs."""
    for item in sequence:
        if isinstance(item, _Anchor) or item.repeat.allows_zero:
            continue

        if isinstance(item, _Group):
            if not item.lookaround and not _can_take(item.body, chars, depth + 1):
                return False
        elif not _run_overlaps(chars, item.chars):
            return False

    return True


def _merge_chains(chains: list[_Chain]) -> _Chain:
    """Merge the chains of paths that meet: every run any of them is inside."""
    live = [run for chain in chains for run in chain.live]
    longest = max(chain.longest for chain in chains)
    widest = tuple(map(max, zip(*(chain.widest for chain in chains), strict=True)))
    return _settle(live, longest, widest)


def _leading_run(sequence: _Sequence, depth: int) -> _CharSet:
    """Return the set of an unbounded run reachable at the alternative's start.

    Optional atoms and nullable groups before it are transparent (they can
    match nothing); the walk stops at the first mandatory item.
    """
    if depth >= _MAX_GROUP_DEPTH:
        return None  # Too nested to analyze: ANY, conservative.

    exposure: _CharSet = _NO_RUN
    for item in sequence:
        if isinstance(item, _Anchor):
            if item == _WORD_BOUNDARY:
                break  # It pins the split, as a mandatory atom would.
            continue

        if isinstance(item, _Group):
            if item.lookaround:
                continue
            if item.repeat.unbounded:
                exposure = _union(exposure, _body_charset(item.body, depth + 1))
            else:
                for inner in item.body:
                    exposure = _union(exposure, _leading_run(inner, depth + 1))
            if not (item.repeat.allows_zero or _group_is_nullable(item, depth)):
                break
            continue

        if item.repeat.unbounded:
            exposure = _union(exposure, item.chars)
        if not item.repeat.allows_zero:
            break

    return exposure


def _leading_chars(body: _Body, depth: int) -> _CharSet:
    """Return the set of characters an iteration of ``body`` can start with.

    Every atom reachable through optional prefixes contributes, including a
    mandatory bounded one: for the repeat-boundary check the trailing run
    supplies the unboundedness, so any overlapping first character merges runs.
    """
    if depth >= _MAX_GROUP_DEPTH:
        return None

    chars: _CharSet = _NO_RUN
    for sequence in body:
        for item in sequence:
            if isinstance(item, _Anchor):
                continue

            if isinstance(item, _Group):
                if item.lookaround:
                    continue
                chars = _union(chars, _leading_chars(item.body, depth + 1))
                if not (item.repeat.allows_zero or _group_is_nullable(item, depth)):
                    break
                continue

            chars = _union(chars, item.chars)
            if not item.repeat.allows_zero:
                break

    return chars


def _body_charset(body: _Body, depth: int) -> _CharSet:
    """Union of every atom set in ``body``, or ANY when too nested to analyze."""
    if depth >= _MAX_GROUP_DEPTH:
        return None

    charset: _CharSet = _NO_RUN
    for sequence in body:
        for item in sequence:
            if isinstance(item, _Atom):
                charset = _union(charset, item.chars)
            elif isinstance(item, _Group) and not item.lookaround:
                charset = _union(charset, _body_charset(item.body, depth + 1))

    return charset


def _is_nullable(sequence: _Sequence, depth: int = 0) -> bool:
    """Return whether an alternative can match the empty string.

    It is nullable only when *every* item can contribute nothing, since one
    mandatory atom forces at least one character. An item contributes nothing
    when its quantifier allows zero (``?``, ``*``, ``{0,3}``), or, for a group,
    when its own body is nullable. This catches ``a?``, ``.*``, ``(...)?`` and
    the multi-atom forms ``a?b?`` / ``a*b*``, while still rejecting ``ab?``.
    Zero-width anchors consume nothing and are skipped.
    """
    for item in sequence:
        if isinstance(item, _Anchor):
            continue
        optional = item.repeat.allows_zero
        if not optional and isinstance(item, _Group):
            optional = _group_is_nullable(item, depth)
        if not optional:
            return False

    return True


def _group_is_nullable(group: _Group, depth: int) -> bool:
    """Return whether any alternative of a group's body can match the empty string.

    A lookaround is judged by its body here, like any other group.
    """
    if depth >= _MAX_NULLABLE_DEPTH:
        return True  # Too deeply nested to analyze: assume nullable (conservative).
    return any(_is_nullable(sequence, depth + 1) for sequence in group.body)


def _is_ambiguous(body: _Body) -> bool:
    """Return whether a repeated group's body can match its input two ways.

    A nullable body (matches the empty string) blows up under repetition, and so
    do overlapping alternatives (one a prefix of another, or equal). Disjoint
    alternatives like ``foo|bar`` are not ambiguous.
    """
    if len(body) == 1:
        return _is_nullable(body[0]) or _is_homogeneous_run(body[0])
    if any(_is_nullable(sequence) for sequence in body):
        return True

    # Cap the pairwise comparison so a pattern with a huge alternation cannot turn
    # the detector itself into the denial-of-service it is meant to prevent; a
    # very large alternation under a repeat is treated as ambiguous.
    if len(body) > _MAX_ALTERNATIVES:
        return True

    atom_lists = [_atom_sets(sequence) for sequence in body]
    for first, left in enumerate(atom_lists):
        for right in atom_lists[first + 1 :]:
            if _alternatives_overlap(left, right):
                return True
    return False


def _atom_sets(sequence: _Sequence) -> list[_CharSet] | None:
    """Return an alternative's sequence of atom sets, or None to bail.

    A quantifier or a group inside the alternative makes precise comparison
    hard, so it returns None and the caller treats the pair as overlapping
    (conservative). A stray quantifier character read as a literal bails the
    same way. Here ``^`` and ``$`` count as the literal characters they are
    spelled with.
    """
    sets: list[_CharSet] = []
    for item in sequence:
        if isinstance(item, _Anchor):
            # ``\b`` and its kin compare as matching anything: conservative.
            sets.append(frozenset(item.char) if item.char in _ANCHORS else None)
            continue
        if isinstance(item, _Group) or item.quantified:
            return None
        if item.lead in "*+?{":
            return None
        sets.append(item.chars)
    return sets


def _alternatives_overlap(
    left: list[_CharSet] | None, right: list[_CharSet] | None
) -> bool:
    """Return whether two alternatives can both match a common string.

    True when every atom up to the shorter length overlaps, so one alternative is
    a prefix of (or equal to) the other in a way the engine can split ambiguously
    under a repeat. ``ab`` vs ``a[b]`` overlap; ``cat`` vs ``car`` do not. A bail
    (``None`` from ``_atom_sets``) is treated as overlapping.
    """
    if left is None or right is None:
        return True
    return all(_overlaps(a, b) for a, b in zip(left, right, strict=False))


def _is_homogeneous_run(sequence: _Sequence) -> bool:
    r"""Return whether a flat body matches a variable-length run of one shared char.

    ``(a{1,3})+`` and ``([a-z]{1,5})+`` blow up exactly like ``(a+)+``: the inner
    quantifier is bounded, but it still matches a *variable*-length run of the same
    character, so an outer repeat can split a homogeneous run many ways. The tell is
    a body whose atoms all share a common character and where at least one atom
    repeats a variable number of times. A separator that cannot be that character
    (the ``\.`` in ``(\d{1,3}\.){3}``) breaks the run, so that pattern is left alone.

    A nested group (or a stray ``|``) inside the body is out of scope here; the
    caller's other checks (nullability, overlapping alternatives) cover those shapes.
    """
    sets: list[_CharSet] = []
    saw_variable = False
    for item in sequence:
        if isinstance(item, _Anchor):
            continue
        if isinstance(item, _Group) or item.lead == "|":
            return False
        sets.append(item.chars)
        saw_variable = saw_variable or item.repeat.variable

    return bool(sets) and saw_variable and _shared_character_exists(sets)


def _repeat_boundary_merges(body: _Body) -> bool:
    """Whether repeating ``body`` lets an unbounded run span the iteration seam.

    A repeated body whose iterations *end* in an unbounded run that overlaps a
    character its next iteration can *start* with (``(a+)+``, ``(a+b?)+``) lets
    the engine split one homogeneous run across iterations many ways: that is
    the catastrophic shape. A mandatory disjoint lead-in
    (``(?:[._-][a-z0-9]+)*``, the slug idiom) makes every seam unambiguous, so
    such a body is safe to repeat even though it contains an unbounded
    quantifier.
    """
    trailing: _CharSet = _NO_RUN
    for sequence in body:
        caught, exposure = _scan(sequence, 0)
        if caught:
            # Usually the whole-pattern scan refused this body already; this
            # keeps the check sound on its own.
            return True
        trailing = _union(trailing, exposure)

    if trailing == _NO_RUN:
        return False
    return _run_overlaps(trailing, _leading_chars(body, 0))


# The ambiguity search.
#
# The shape checks above read a repeated group's body as written, so an inner
# group, an optional part or a bounded repeat hides an ambiguity from them:
# ``((a|a))+``, ``(a(?:a)?)+``, ``((a|ab)(c|bc))+``. The search spells the body
# out as a small automaton instead and asks the two questions that decide
# whether repeating it backtracks exponentially. Can one string take two paths
# through one iteration? Can one iteration end where a longer path through it
# could go on with a character that starts the next one?


# Two paths walking in step: where each stands, and whether they ever parted.
_Pair = tuple[int, int, bool]


class _Automaton:
    """A group body spelled out as states, with moves on a set and skips."""

    def __init__(self, reader: _Reader) -> None:
        """Start an empty automaton that spends ``reader``'s step budget."""
        self.reader = reader
        self.moves: list[list[tuple[_CharSet, int]]] = []
        self.skips: list[list[int]] = []
        self.accept = -1  # where a path has matched one iteration, once spelled
        # Set once two skip paths reach one state: they match the same (empty)
        # input two ways, and a skip cycle is a nullable loop.
        self.skips_twice = False
        self._closures: dict[int, tuple[int, ...]] = {}

    def state(self) -> int:
        """Add a state and return it."""
        self.reader.spend()
        self.moves.append([])
        self.skips.append([])
        return len(self.moves) - 1

    def body(self, body: _Body, entry: int, depth: int) -> int:
        """Spell out ``body`` from ``entry``; return the state it ends in."""
        if depth >= _MAX_GROUP_DEPTH:
            raise _PatternTooComplexError  # Too nested to spell out: fail closed.

        if len(body) == 1:
            return self._sequence(body[0], entry, depth)

        end = self.state()
        for sequence in body:
            start = self.state()
            self.skips[entry].append(start)
            self.skips[self._sequence(sequence, start, depth)].append(end)
        return end

    def _sequence(self, sequence: _Sequence, entry: int, depth: int) -> int:
        """Spell out one alternative; an anchor consumes nothing."""
        state = entry
        for item in sequence:
            if isinstance(item, _Anchor):
                continue

            # A lookaround with one count to try is as inert as an anchor.
            # It is skipped here, since a count too large to spell out would
            # read as an open one (``(?=a){65}``).
            fixed = not item.repeat.variable
            if isinstance(item, _Group) and item.lookaround and fixed:
                continue

            state = self._repeat(item, state, depth)
        return state

    def _repeat(self, item: _Atom | _Group, entry: int, depth: int) -> int:
        """Spell out an item under its quantifier, copy by copy.

        The optional copies nest (each one skips straight to the end), so a
        bounded repeat has one path per count, exactly as the engine reads
        ``a{0,3}``; a nested optional ``a?a?`` would have two for ``a``.
        """
        low = min(item.repeat.low, _MAX_SPELLED_REPEAT)
        high = item.repeat.high
        if high is not None and high > _MAX_SPELLED_REPEAT:
            high = None

        state = entry
        for _ in range(low):
            state = self._once(item, state, depth)

        if high is None:
            loop = self.state()
            end = self.state()
            self.skips[state].append(loop)
            self.skips[self._once(item, loop, depth)].append(loop)
            self.skips[loop].append(end)
            return end

        if high <= low:
            return state

        end = self.state()
        for _ in range(high - low):
            self.skips[state].append(end)
            state = self._once(item, state, depth)
        self.skips[state].append(end)
        return end

    def _once(self, item: _Atom | _Group, entry: int, depth: int) -> int:
        """Spell out one copy of an item from ``entry``; return where it ends.

        A lookaround consumes nothing, so a copy of it ends where it started.
        Under a quantifier that leaves the count open, that is two ways to
        match nothing, which the skips then show (``(?=a)?``, ``(?!b)*``).
        """
        if isinstance(item, _Group):
            if item.lookaround:
                return entry

            return self.body(item.body, entry, depth + 1)

        target = self.state()
        self.moves[entry].append((item.chars, target))
        return target

    def closure(self, state: int) -> tuple[int, ...]:
        """Return the states skips reach from ``state`` (see ``skips_twice``)."""
        cached = self._closures.get(state)
        if cached is not None:
            return cached

        reached = []
        seen = {state}
        pending = [state]
        while pending:
            current = pending.pop()
            self.reader.spend()
            reached.append(current)
            for target in self.skips[current]:
                if target in seen:
                    self.skips_twice = True
                    continue
                seen.add(target)
                pending.append(target)

        result = self._closures[state] = tuple(reached)
        return result

    def live(self, states: tuple[int, ...]) -> list[int]:
        """Keep the states a path can stand in: ones with a move, or the end."""
        return [state for state in states if state == self.accept or self.moves[state]]

    def steps(self, pair: _Pair) -> Iterator[_Pair]:
        """Yield where two paths go on one shared character, and whether they parted."""
        left, right, parted = pair
        for left_chars, left_target in self.moves[left]:
            for right_chars, right_target in self.moves[right]:
                if not _overlaps(left_chars, right_chars):
                    continue

                apart = parted or left_target != right_target
                right_states = self.live(self.closure(right_target))
                for left_next in self.live(self.closure(left_target)):
                    for right_next in right_states:
                        yield left_next, right_next, apart or left_next != right_next


def _matches_two_ways(
    reader: _Reader, body: _Body, *, few_iterations: bool, repeated: bool = True
) -> bool:
    """Whether repeating ``body`` lets the engine match one input two ways.

    Two paths walk the automaton in step on the same input. They give the
    repeat two ways to match when both finish an iteration after having parted
    somewhere (``((a|a))+``), or when one finishes while the other could go on
    with a character an iteration can start with (``(a(?:a)?)+``, where ``aa``
    is one iteration or two). Paths that part and die (a hostname label's
    ``[a-z0-9-]{0,61}[a-z0-9]``) are fine, and so are two ways through one
    iteration under ``few_iterations`` (see ``_FEW_ITERATIONS``).

    A body that is not ``repeated`` has no next iteration to spin on or to run
    into, so only two parted paths that finish together count.
    """
    automaton = _Automaton(reader)
    start = automaton.state()
    accept = automaton.accept = automaton.body(body, start, 0)

    initial = automaton.closure(start)
    if repeated and accept in initial:
        return True  # A nullable body: the repeat can spin on nothing.

    leading: _CharSet = _NO_RUN
    for state in initial:
        for chars, _ in automaton.moves[state]:
            leading = _union(leading, chars)

    # Every pair is charged before it is stored, a repeated one included, so
    # the budget bounds the memory of the search as well as its time.
    starts = automaton.live(initial)
    pending: list[_Pair] = []
    for left in starts:
        for right in starts:
            reader.spend()
            pending.append((left, right, left != right))

    seen = set(pending)
    while pending:
        if automaton.skips_twice and not few_iterations:
            return True

        pair = pending.pop()
        if pair[0] == accept:
            if _finishes_two_ways(
                automaton,
                pair,
                leading,
                few_iterations=few_iterations,
                repeated=repeated,
            ):
                return True
            continue
        if pair[1] == accept:
            continue  # The mirrored pair, also pending, asks the same.

        for following in automaton.steps(pair):
            reader.spend()
            if following not in seen:
                seen.add(following)
                pending.append(following)

    return automaton.skips_twice and not few_iterations


def _finishes_two_ways(
    automaton: _Automaton,
    pair: _Pair,
    leading: _CharSet,
    *,
    few_iterations: bool,
    repeated: bool,
) -> bool:
    """Judge a pair whose first path has just finished an iteration."""
    _, other, parted = pair
    if other == automaton.accept:
        return parted and not few_iterations

    if not repeated:
        return False

    return any(_run_overlaps(leading, chars) for chars, _ in automaton.moves[other])
