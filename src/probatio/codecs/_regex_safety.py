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
- a variable-length run of one character: ``(a{1,3})+``, ``([a-z]{1,5})+``.

The other family is two adjacent unbounded quantifiers on atoms whose character
sets overlap, where the engine can split the input between them many ways:

- ``a+a+``, ``\d+\d+``, ``.*.*``, ``[a-z]+[a-z]*``;
- the same pair seen through anything transparent between the runs: a group
  boundary (``(a+)a+``, ``(?:a+a+)``), an optional atom (``a+b?a+``), or a
  zero-matching run (``a*b*a*``).

Disjoint adjacent quantifiers (``\w+\s+``, ``\d+\D+``) do not backtrack and are
left alone. So is a repeated group whose iterations cannot merge because a
mandatory disjoint atom guards the seam: ``(?:[._-][a-z0-9]+)*`` (the slug
idiom) and ``(a+b)+`` are linear and pass. The *separated* overlap ``X+cX+``
with ``c`` in ``X`` also passes: it is quadratic rather than exponential, and it
is the shape of the canonical email pattern; refusing it would push users to
disable the guard entirely.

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

# Up to this length a pattern is searched directly; past it the positions of a
# searched character are indexed once, so repeated searches stay logarithmic.
_DIRECT_SEARCH_LIMIT = 512

# Anything ``int()`` could read: a cheap filter that turns away a brace body
# like ``{x{y{z}`` before any slicing, so a pattern built from thousands of
# open braces cannot make each one copy the rest of the pattern.
_INT_LIKE = re.compile(r"[\s\w+-]*")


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
    return bool(positive - negated)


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
    return left | right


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
    if "\\" in chars:
        return None  # Escapes inside a class: do not try to analyze, assume ANY.

    collected: set[str] = set()
    index = 0
    while index < len(chars):
        if index + 2 < len(chars) and chars[index + 1] == "-":
            start, end = chars[index], chars[index + 2]
            if start <= end:
                if ord(end) - ord(start) >= _MAX_CLASS_SIZE:
                    return None  # An enormous range: treat as ANY, do not expand it.
                collected.update(map(chr, range(ord(start), ord(end) + 1)))
            index += 3
        else:
            collected.add(chars[index])
            index += 1
        if len(collected) >= _MAX_CLASS_SIZE:
            return None  # Many ranges adding up: still cap the work.

    frozen = frozenset(collected)
    return ("neg", frozen) if negated else frozen


# The tree. Nodes are named tuples rather than dataclasses: a long pattern
# builds one per atom, and a tuple is the cheapest immutable thing to build.


class _Quantifier(NamedTuple):
    """What the checks ask of a quantifier, answered once when it is read."""

    allows_zero: bool  # the item may match nothing (``*``, ``?``, ``{0,3}``)
    unbounded: bool  # no upper bound (``*``, ``+``, ``{2,}``)
    repeats: bool  # can repeat two or more times (``+``, ``{2}``, ``{1,3}``)
    variable: bool  # spans more than one count (``?``, ``{1,3}``, not ``{3}``)


# A quantifier that changes nothing: what an item without one carries, and
# what a brace that never closes (``a{``) reads as.
_INERT = _Quantifier(allows_zero=False, unbounded=False, repeats=False, variable=False)
_SYMBOL_QUANTIFIERS = {
    "*": _Quantifier(allows_zero=True, unbounded=True, repeats=True, variable=True),
    "+": _Quantifier(allows_zero=False, unbounded=True, repeats=True, variable=True),
    "?": _Quantifier(allows_zero=True, unbounded=False, repeats=False, variable=True),
}
_QUANTIFIER_LEADS = frozenset("*+?{")

# The atoms with syntax of their own; any other character is a plain literal.
_ATOM_SYNTAX = frozenset("\\[.")


class _Anchor(NamedTuple):
    """A zero-width ``^`` or ``$``: transparent to every run."""

    char: str


_ANCHORS = {"^": _Anchor("^"), "$": _Anchor("$")}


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


_Item = _Anchor | _Atom | _Group
_Sequence = tuple[_Item, ...]
_Body = tuple[_Sequence, ...]


class _PatternTooComplexError(Exception):
    """Raised when reading a pattern would exceed its item budget."""


class _Reader:
    """Read a pattern into the tree: the one place that knows regex syntax.

    Two readings of the syntax live here, and they are deliberately not quite
    the same. The *structural* walk (``_closing_paren``, ``_alternatives``,
    ``repeated_groups``) skips escapes and closes a class at its first
    unescaped ``]``. The *atom* reader (``_sequence``) closes a class at its
    first ``]`` even when escaped, and reads the rest of the class as atoms. A
    class with a backslash is ANY either way, and the verdicts this guard has
    always given depend on both readings, so neither is "fixed" into the other.
    """

    def __init__(self, pattern: str) -> None:
        """Prepare to read ``pattern``; nothing is parsed yet."""
        self.pattern = pattern
        self._bodies: dict[tuple[int, int], _Body] = {}
        # The ``)`` closing the ``(`` at a position, or ``None`` when it never
        # closes; shared by every walk, so nested groups are matched once.
        self._closers: dict[int, int | None] = {}
        self._positions: dict[str, list[int]] = {}
        self._literals: dict[str, frozenset[str]] = {}
        # Classes by their source text, so a repeated ``[a-z]`` is one set,
        # and the expansion budget left for distinct ones.
        self._classes: dict[str, _CharSet] = {}
        self._expansion_left = _MAX_EXPANDED_CHARS
        self._items_left = max(_ITEMS_PER_CHAR * len(pattern), _MIN_ITEM_BUDGET)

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

            if char in _ATOM_SYNTAX:
                chars, index = self._atom(index, end)
            else:
                # A plain literal, by far the most common atom, read inline.
                chars = literals.get(char)
                if chars is None:
                    chars = literals[char] = frozenset(char)
                index += 1

            if index < end and pattern[index] in _QUANTIFIER_LEADS:
                quantifier, index = self._quantifier(index, end)
                items.append(_Atom(chars, char, quantifier or _INERT, quantified=True))
            else:
                items.append(_Atom(chars, char, _INERT, quantified=False))

        return tuple(items)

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

        ``None`` (ANY) stands for an atom this heuristic does not analyze (``\b``,
        ``\A``, an unknown escape), which is conservative: ANY overlaps everything.
        A class ends at its first ``]``, escaped or not; a class holding a
        backslash is ANY anyway, and the rest of it reads as literal atoms.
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
                return None, index + 2
            return frozenset({escaped}), index + 2  # An escaped literal like \. or \+.

        if char == "[":
            close = self._find("]", index + 1, end)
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
        self._classes[body] = chars
        return chars

    def _quantifier(self, index: int, end: int) -> tuple[_Quantifier | None, int]:
        """Read the quantifier at ``index`` (with any lazy or possessive suffix).

        Any ``{`` reads as a brace quantifier running to the next ``}`` before
        ``end``, whatever sits between; an unterminated one takes just the
        ``{``. Either way the reader always moves forward.
        """
        if index >= end:
            return None, index

        char = self.pattern[index]
        if char in _SYMBOL_QUANTIFIERS:
            quantifier, after = _SYMBOL_QUANTIFIERS[char], index + 1
        elif char == "{":
            close = self._find("}", index, end)
            if close == -1:
                quantifier, after = _INERT, index + 1
            else:
                quantifier = self.brace(index + 1, close)
                after = close + 1
        else:
            return None, index

        if after < end and self.pattern[after] in "?+":
            after += 1
        return quantifier, after

    def brace(self, start: int, end: int) -> _Quantifier:
        """Read the brace body ``[start, end)`` the way ``int()`` reads its parts.

        ``{2,}`` and ``{,}`` are unbounded; ``{2}`` and ``{1,3}`` repeat; a
        lower bound that is empty or zero allows zero. A part ``int()`` cannot
        read counts as no number at all, so ``{x}`` changes nothing, while
        extra commas are simply ignored: ``{1,2,3}`` reads as ``{1,2}``.
        """
        first_comma = self._find(",", start, end)
        if first_comma == -1:
            count = self._int(start, end)
            return _Quantifier(
                allows_zero=self._is_zero(start, end),
                unbounded=False,
                repeats=count is not None and count >= _MIN_DANGEROUS_REPEAT,
                variable=False,
            )

        second_comma = self._find(",", first_comma + 1, end)
        upper_end = end if second_comma == -1 else second_comma
        lower = self._int(start, first_comma) if first_comma > start else 0
        upper = self._int(first_comma + 1, upper_end)
        open_ended = first_comma + 1 == upper_end
        return _Quantifier(
            allows_zero=self._is_zero(start, first_comma),
            unbounded=first_comma == end - 1,
            repeats=open_ended
            or (upper is not None and upper >= _MIN_DANGEROUS_REPEAT),
            variable=open_ended
            or (upper is not None and lower is not None and upper > lower),
        )

    def _int(self, start: int, end: int) -> int | None:
        """Return ``int()`` of ``[start, end)``, or ``None`` when it is not one."""
        if not _INT_LIKE.fullmatch(self.pattern, start, end):
            return None
        try:
            return int(self.pattern[start:end])
        except ValueError:
            return None

    def _is_zero(self, start: int, end: int) -> bool:
        """Whether a lower bound allows zero: empty, or nothing but zero digits.

        Digit by digit, so neither a superscript ``²`` (a digit ``int()``
        refuses) nor thousands of zeros (past ``int()``'s digit limit) raise.
        """
        if start >= end:
            return True
        if not _INT_LIKE.fullmatch(self.pattern, start, end):
            return False
        text = self.pattern[start:end]
        return text.isdecimal() and all(int(digit) == 0 for digit in text)

    def _brace_is_unbounded(self, opened: int) -> bool:
        """Whether the brace at ``opened`` reads as ``{n,}``: comma, then ``}``.

        Answered from positions alone, so the structural walk can ask it of
        every ``{`` in a long pattern without copying out each brace body.
        """
        close = self._find("}", opened, len(self.pattern))
        return close != -1 and self._find(",", opened + 1, close) == close - 1

    def repeated_groups(self) -> Iterator[tuple[_Body, bool]]:
        """Yield every group quantified to repeat, with whether it holds a repeat.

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

                quantifier, _ = self._quantifier(index + 1, length)
                repeats = quantifier is not None and quantifier.repeats
                if repeats:
                    body_start = self._strip_modifier(opened + 1, index)
                    yield self.body(body_start, index), holds_repeat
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


def is_catastrophic(pattern: str) -> bool:
    """Return whether ``pattern`` has a known catastrophic-backtracking shape.

    Two families: an unbounded quantifier on an ambiguous group (nesting, a
    nullable body, or overlapping alternatives), and two adjacent unbounded
    quantifiers on overlapping character sets.
    """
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
    if any(_scan(sequence, 0)[0] for sequence in reader.body(0, len(pattern))):
        return True

    # A repeat of 2+ (``+``, ``*``, ``{2,}``, ``{2}``, ``{,3}`` ...) drives
    # backtracking; a fixed ``{15}`` on an unbounded body is just as
    # exponential as ``+``, so it counts too. A repeat inside the body only
    # blows up when a run can span the iteration seam (``(a+)+``); a mandatory
    # disjoint lead-in (``(?:[._-][a-z0-9]+)*``) keeps every seam unambiguous.
    return any(
        _is_ambiguous(body) or (holds_repeat and _repeat_boundary_merges(body))
        for body, holds_repeat in reader.repeated_groups()
    )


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
            continue  # Zero-width anchors are transparent to a run.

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
            # A mandatory atom breaks the run, even one drawn from the same
            # set: ``X+cX+`` with ``c`` in ``X`` is quadratic, not exponential,
            # and it is the shape of the canonical email pattern
            # (``[\w.-]+\.[a-z]{2,}``). Refusing that would push users to turn
            # the guard off, so the separated form is deliberately left alone.
            # An optional atom, by contrast, is transparent.
            exposure = _NO_RUN

    return False, exposure


def _scan_group(group: _Group, exposure: _CharSet, depth: int) -> tuple[bool, _CharSet]:
    """Scan one group; return (catastrophic, the exposure past it).

    The body is scanned for internal overlaps, then the group is treated as
    one item whose leading and trailing runs meet the surrounding runs.
    """
    if group.lookaround:
        return False, exposure  # It consumes nothing, so it is transparent.

    if depth + 1 >= _MAX_GROUP_DEPTH:
        return True, None  # Too nested to analyze: fail closed.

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
    same way. Here an anchor counts as the literal character it is spelled with.
    """
    sets: list[_CharSet] = []
    for item in sequence:
        if isinstance(item, _Anchor):
            sets.append(frozenset(item.char))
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
            # Usually the whole-pattern scan refused this body already, but it
            # does not look inside a lookaround, and a repeated lookaround's
            # body is scanned here for the first time: ``(?=(a+a+))+``.
            return True
        trailing = _union(trailing, exposure)

    if trailing == _NO_RUN:
        return False
    return _run_overlaps(trailing, _leading_chars(body, 0))
