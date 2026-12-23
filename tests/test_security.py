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

import pytest

import probatio as p
from probatio._compile import recursion_guard
from probatio.codecs import _regex_safety
from probatio.codecs._regex_safety import (
    _MAX_GROUP_DEPTH,
    _MAX_NULLABLE_DEPTH,
    _MAX_STEP_BUDGET,
    _NO_CHAIN,
    _Automaton,
    _Body,
    _body_charset,
    _can_take,
    _chain_group,
    _group_is_nullable,
    _leading_chars,
    _leading_run,
    _PatternTooComplexError,
    _Reader,
    _repeat_boundary_merges,
    is_catastrophic,
)
from probatio.codecs.jsonschema._decode import _json_size
from probatio.error import SchemaError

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
    # A lookaround consumes nothing, but the engine backtracks through its body.
    "(?=(a+a+))+",
    "x(?=a+a+$)",
    # A stray ")" takes the depth below zero; a "(" brings it back, and the
    # "|" inside that group then splits the top level.
    "a)(b|c+c+",
    # An anchor in an alternative compares as the literal it is spelled with.
    "(^a|^a)+",
    # A stray "{" read as a literal makes the overlap comparison bail.
    "(a|{)+",
    # A "{" the engine reads as a literal is one here too, and so is the text
    # behind it: the repeats written there count.
    "^({{*)*$",
    "^(?:x{a*a*}y)+$",
    "^(a{x}+}*)+$",
    "^(x{+{*)+$",
    "a{}+}+",
    "a{2+2+",
    "a{ 2}+}+",
    "a{1,2,3}+}+",
    "a{²}+}+",
    # An escaped "]" and a "(" are members of the class, and the group after it
    # is the nested repeat.
    r"[\](](b+)+",
    # An escaped "]" does not end a class: the class still runs over "x".
    r"^(x[\]x]*)+$",
    r"^(x[^\]]*)+$",
    r"(x[\\\]x]*)+$",
    # An ambiguity behind an inner group, an optional part or a bounded repeat,
    # which the shape checks read past.
    "((a|a))+$",
    "((a|a)b)+$",
    "((a{1,30})){1,30}$",
    "((a|ab)(c|bc))+$",
    "(?:a(?:|b)(?:|b))+$",
    "(a(?:a)?)+$",
    "(ba?a?)+$",  # one iteration matches "ba" two ways
    r"(\w+c)+$",  # an iteration ends where a longer one could go on
    "((a|a)){5}",  # just past the few iterations a two-way body may take
    # A zero-width assertion separates nothing.
    r"(a+(?:\B))+$",
    r"a+\Ba+$",
    # Syntax ECMA-262 does not have and the analysis does not read is refused.
    "(a+(?#x))+$",
    "(?#x)a",
    "(?x)(a+ )+$",
    "(?x)(a| a)+$",
    "(?ix:a)",
    "(?-x:a)",
    r"(\d)(?(1)a|b)",
    r"^(?P<n>a)(?P=n)+a+(?P=n)+a+$",  # a named backreference hides a run
    # Under (?i) "a" and "A" are one character to the engine.
    "(?i)(a|A)+$",
    "(?i:a+A+)$",
    # Too many runs, each able to take the separator after it: n^k work.
    r"\w+c\w+c\w+$",
    r"\w+c\w+c\w+c\w+c\w+c\w+$",
    ".*a.*a.*a.*a.*a.*a$",
    r"^\w+c\w+c\w+c\w+$",  # an anchored start buys one run, not two
    r"(\w+c)(\w+c)(\w+)$",  # the chain runs through group boundaries
    r"(?=\w+c\w+c\w+$)",  # and through a lookaround's own body
    # A backreference is read as any character, which overlaps every run.
    r"(a)\1+a+",
    # A body that is empty or matches nothing two ways, seen only once spelled out.
    "((?=a))+",  # a lookaround consumes nothing, so the body is nullable
    "((a?)?b)+",  # the outer and the inner group both skip the a
    # A lookaround with an open count is tried at every count, each a way
    # through nothing.
    "^((?=a)?a)+$",
    "^((?!b)*a)+$",
    "^((?=a)+a)+$",
    "^((?<=a)?a)+$",
    "^((?<!b){1,2}a)+$",
    "^((?=a)??a)+$",  # lazy tries the same counts, in the other order
    # A brace the atom reader takes as a quantifier hides groups from the
    # whole-pattern scan; the repeated group is still judged on its own.
    "x{(a+a+b)+}",
    "x{" + "(" * (_MAX_GROUP_DEPTH + 1) + "a" + ")" * _MAX_GROUP_DEPTH + ")+}",
    # Under (?i) the dotted capital I matches "i", though it lower-cases to two
    # code points.
    "(?i:(ib|\u0130b)+)$",
    "(?iu:(ib|\u0130b)+)$",
    "(?i)(\ufb05|\ufb06)+$",  # two ligatures that upper-case to the same "ST"
    "(?i)(k|\u212a)+$",  # the Kelvin sign
    # Under (?u:...) "\w" takes far more than the ASCII it is compiled as.
    "(?u:(\\w|é)+)$",
    "(?u:^(\\w)(\\1|é)+$)",
    "(?u:a)",
    # A one-character group that holds a negated class is still read.
    r"^([^a]|b)(\1|c)+$",
    # A character spelled by its number is that character.
    r"(ab|\x61b)+$",
    r"(ab|\u0061b)+$",
    r"(ab|\U00000061b)+$",
    r"(ab|\141b)+$",
    r"(a\0|a\00)+$",
    r"(?i)(ab|\u0041b)+$",
    # An escape that is read as ANY takes its digits or its name along.
    r"(a|\N{LATIN SMALL LETTER A})+$",
    r"(a|\U99999999)+",
    # A backreference to a one-character group is that character again.
    r"^(a|b)(\1|a)+$",
    r"(?i)^(a)(\1|A)+$",
    r"^[(](a)\1+a+$",  # a parenthesis in a class opens no group
    # Any other may repeat several characters, or none: a run of anything.
    r"^(ab)((\1c|abc))+$",
    r"^(a)(\1+)+$",
    r"^(a\1)+$",  # a group that refers to itself
    # An atomic group is Python syntax the analysis does not read.
    "(a+(?>))+$",
    "(?>a+)+$",
    # Short repeats in a row multiply like one long repeat.
    "((a|a)){4}" * 5 + "$",
    # A run before a lookahead retries its body at every place it could stop.
    r"^.*(?=\w+c\w+c\w+$)",
    r"^(?:\w(?!\w+c\w+c\w+$))+$",  # and so does an unbounded group around it
    r"^(?:x(?:\w(?!\w+c\w+c\w+$))?)+$",  # however deep in that group it sits
    r"^.*c(?:\w(?!\w+c\w+$))+$",  # a run before the group counts as well
    r"^(?:\w(?!\w+c\w+c\w+$)){1,5000}$",  # a bounded repeat retries as much
    r"^(?:(?:(?:\w(?!\w+c\w+c\w+$)){4}){4}){4}$",  # also when short ones nest
    r"^.*c(?:-(?:\w(?!\w+c\w+$))+)+$",  # the run before an outer group counts
    r"^.*c(?:-(?:\w(?!\w+c\w+$))+){1,5000}$",
    # A bound too large to spell out is a run like an unbounded one.
    r"^\w{1,100000}(?=\w+c\w+c\w+$)",
    r"\w{1,100000}c\w{1,100000}c\w{1,100000}$",
    # A run that can match nothing does not end the chain before it.
    r"\w+c\w+\s*c\w+$",
    # A comment after a class, and after an escaped parenthesis, is a comment.
    "[a](?#x)(a+)+$",
    r"\((?#x)(a+)+$",
    "[]](?#x)a",
    "[^]](?#x)a",
    # Few iterations do not excuse a body with many ways through it.
    "(" + "(a|a)" * 20 + "){4}$",
    "((a|a)(a|a)(a|a)(a|a)(a|a)(a|a)(a|a)(a|a)){4}$",
    "((a|a)(a+)?){2}",  # nor one holding an unbounded repeat
    "(" + "(" * _MAX_GROUP_DEPTH + "a|a" + ")" * _MAX_GROUP_DEPTH + "){2}",
    "(?:a{0,1}a)+",
    # A run goes on through another one it could take, and past what ends that.
    r"\w+ca+b\w+ca+b\w+$",
    r"\w+a{1,65}b\w+a{1,65}b\w+a{1,65}b\w+$",
    # A group repeated past what can be spelled out is a run as well.
    r"^(?:\w){1,100000}c(?:\w){1,100000}c(?:\w){1,100000}c(?:\w){1,100000}$",
    r"^(?:\w\w){1,100000}c(?:\w\w){1,100000}c(?:\w\w){1,100000}c(?:\w\w){1,100000}$",
    # Short bounded runs multiply the ways to split a chain.
    r"^\w{1,64}c\w{1,64}c\w{1,64}c\w{1,64}c\w{1,64}c\w{1,64}$",
    r"^\w{1,64}-?\w{1,64}-?\w{1,64}-?\w{1,64}-?\w{1,64}-?\w{1,64}$",
    "^" + r"\w?" * 30 + "$",
    r"\w{1,64}c\w{1,64}c\w{1,64}$",  # a search gets fewer than an anchored match
    r"[\D]+c[\D]+c[\D]+$",  # a class escape that is not read takes anything
    r"[a-\d]+c\w+c\w+$",
    # A negated class leaves out only the whitespace both dialects agree on.
    "^([^\\s]\x85|\x85)+$",
    "^([^\\s]\x1c|\x1c)+$",
    # A run goes on through a repeated group it could take whole.
    r"\w+c(?:a)+b\w+c(?:a)+b\w+$",
    r"\w+c(?:(?:a|-)x?(?=a))+b\w+c\w+$",
    "\\w+c" + "(?:" * _MAX_GROUP_DEPTH + "-" + ")" * _MAX_GROUP_DEPTH + "+b\\w+c\\w+$",
    # The more long runs a chain holds, the fewer short ones it has room for.
    r"^\w+c\w+c\w+c\w{1,4}$",
    r"^\w+c\w+c\w{1,16}c\w{1,16}$",
    r"^\w+c\w{1,64}c\w{1,64}c\w{1,64}$",
    r"\w+c\w+c\w{1,4}$",
    r"\w+c\w{1,32}c\w{1,32}$",
    r"\w+c(?:-\w{1,64}){1,2}c(?:\w+)+c\w{1,64}c\w{1,64}$",
    # A short bounded group is a short run as well.
    "^" + r"(?:\w)?" * 30 + "$",
    "^" + "c".join([r"(?:\w){1,64}"] * 6) + "$",
    "^([^\\s]a|\x85a)+$",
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
    "(a{)*",  # a brace that never closes is a literal, so the body is not nullable
    # Adjacent quantifiers on disjoint character sets do not backtrack.
    "a+b+",
    r"\w+\s+\w+",
    r"\d+\D+",
    "[a-z]+[0-9]+",
    r"https?://\w+",
    r"a+\d+",
    # Odd-but-parseable shapes the scanner must walk without tripping.
    r"\bword",  # a zero-width escape, read as an anchor
    "x[abc",  # an unterminated class
    "(abc",  # an unterminated group
    "b\\",  # a trailing backslash
    "[z-a]+[z-a]+",  # an inverted range yields an empty (non-overlapping) set
    "ab)cd",  # a stray closing parenthesis
    "a+?b",  # a lazy quantifier
    "(a|a){2",  # a brace that never closes is a literal, not a repeat
    "(a|a){x}",  # nor is one that holds no number
    # Distinct alternatives that diverge on a later atom never co-match.
    "(cat|car)+",  # the third character differs
    "(ab|ac)+",  # the second character differs
    # Variable inner quantifiers whose run is broken by a disjoint separator.
    r"(\d{1,3}\.){3}\d{1,3}",  # the dotted-quad shape: digits split by a literal dot
    "(ab{1,3})+",  # the variable run of b is anchored by the leading a
    "(a{1,3}x)+",  # the variable run of a is closed by a mandatory x
    "(a{3})+",  # a fixed count is one length, so no ambiguous split
    "(a{1,3}(b))+",  # the nested group is seen through, and its b closes the run
    "(a{x,y})+",  # a non-numeric brace is a literal, not a variable repeat
    "(a{1-2})+",  # a brace that holds no bound is no repeat
    "(a{.})+",  # nor is one that does not even look like a number
    "(a{²})+",  # a superscript is no digit to the engine
    "(a{,}b)+",  # an empty pair of bounds is a repeat of any length, closed by the b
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
    # The separated overlap X+cX+ is polynomial, not exponential, and it is the
    # shape of the canonical email pattern; two such runs pass, three when the
    # pattern is anchored at the start.
    r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$",
    r"\w+c\w+$",
    r"^\S+@\S+\.\S+$",
    r"^\w+c\w+c\w+$",
    r"^[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z]{2,}$",  # the group is one run, not two
    # Near neighbors of the ambiguity bypasses that match each input one way.
    "(a|b)+$",
    "((a|b))+$",  # an inner group of disjoint alternatives
    "((a|b)c)+$",
    "(a(?:bc)?)+$",  # "a" ends an iteration, but "b" cannot start one
    r"^\s*\w+\s*$",
    r"^((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$",
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$",
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12},?)+$",
    r"^#(?:[0-9a-fA-F]{3}){1,2}$",
    # Two ways through one iteration cost ways^n; a few iterations stay cheap.
    r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}[0-9]+$",
    "((a|a)){4}",
    # A word boundary pins the split between two runs; (?i) alone is harmless.
    r"^\w+\b.*$",
    r"a+(\ba+)",  # and at the start of a group, too
    "(?i)^(foo|bar)+$",
    "(?i:a+)b+",
    # A lookaround's body is scanned, and a clean one passes.
    r"^(?=.*\d)(?=.*[a-z])(?=.*[A-Z]).{8,}$",
    "((?=a)a)+",  # and one inside a repeated group consumes nothing
    "^((?=a){2}a)+$",  # a fixed count of one leaves the engine no choice
    "^((?=a){65}a)+$",  # also when the count is too large to spell out
    "^(?=a)?a+$",  # an optional one outside a repeat is tried once
    "^(?:(?=a)?a){3}$",  # and a short repeat has few ways to try it
    # A bound too large to spell out reads as unbounded; the b still closes it.
    "(a{1,100}b)+",
    # Inside a character class, and after a backslash, "(?#" is punctuation.
    "^[(?#)]+$",
    "^[(?x)]+$",
    "^[](?#]+$",
    "^[^](?(]+$",
    r"^[\](?#]+$",
    r"\(?#",
    r"\(?P=n",
    "[(?#",  # a class that never closes
    # A backreference to a one-character group cannot span two branches.
    r"(a)(b|\1)+$",
    r"^(a)(\1b)+$",
    r"""^(["'])[a-z]+\1$""",  # the matching quote
    r"""^(?P<quote>["'])[a-z]+\1$""",
    r"^(?:x)(\d)\1{3}$",
    r"^(\w+)\s\1$",  # a repeated word
    r"^\2(a)(b)$",  # a group that has not opened yet
    r"^(a)\9$",  # one that does not exist
    r"^(a\)(b)\1",  # and one that never closes
    r"^(a)(b)\1\2\1$",  # each group is read once, however often it is named
    r"(\1+a+",  # a group that names itself and never closes
    # Nor is "(?i)" a flag there: the pattern keeps telling "a" from "A".
    "[(?i)](a|A)+$",
    r"\(?i)(a|A)+$",
    # A zero upper bound is no copy at all.
    "(?:a{0,0}a)+",
    "(?:a{,0}a)+",
    r"^(?:[01]?[0-9][0-9]?\.){3}[01]?[0-9][0-9]?$",  # the dotted quad
    # Two of them (an address range) share the pattern's path budget and fit.
    r"^(?:[01]?[0-9][0-9]?\.){3}[0-9]+-(?:[01]?[0-9][0-9]?\.){3}[0-9]+$",
    "((a|a)){4}" * 4 + "$",  # as do a few short two-way repeats
    # A lookahead with nothing before it, or a run that cannot enter it.
    r"^(?=\w+c\w+c\w+$)",
    r"^\s*(?=\w+c\w+c\w+$)",
    r"^\w+(?=-\w+c\w+c\w+$)",  # or one that must first pass a separator
    # A lookahead in an unbounded group may hold the runs that still fit.
    r"^(?:(?!--)[a-z0-9-])+$",
    r"^(?:(?!.*bad)\w)+$",
    r"^(?:\w(?!\w+c\w+$))+$",
    r"^(?:(?!--)[a-z0-9-]){1,63}$",  # also in a bounded repeat
    r"^(?:[a-z](?![a-z]*--)){2}$",
    r"(?a:\w+)$",  # the ASCII flag is what the decoder compiles with anyway
    # Under (?i) a character whose upper case is several stays apart from them.
    "(?i)(\u00df|s)+",
    "(?i)(\ufb00|f)+",
    "(?i)[^\u00df]+\u00df+$",
    # Short bounded runs chain no further than their bounds.
    r"^\w{1,64}c\w{1,64}c\w{1,64}$",
    r"\w{1,16}c\w{1,16}c\w{1,16}$",
    r"^\+?\d{1,3}[- ]?\d{1,4}[- ]?\d{1,4}[- ]?\d{1,9}$",
    r"^\d?\d?\d?\d?$",
    "^a?b?c?d?e?f?g?h?i?j?k?l?m?n?o?p?q?r?s?t?u?v?w?x?y?z?$",
    r"^[a-z0-9]{1,63}(?:\.[a-z0-9]{1,63})*$",
    # A numbered character that differs from its neighbour stays distinct.
    r"(ab|\x62b)+$",
    r"^\x41+$",
    r"^[\x41-\x5a]+\n$",
    r"\w+\s*-\w+$",  # a run that can vanish, then a separator neither takes
    # A run pinned between separators it cannot take adds nothing to the chain.
    r"[\w.]+\.[a-z]+\.\w+$",
    r"\w+ca+b\w+$",
    # A class reads the escapes in it, so the ``@`` of an email pins the split.
    r"[\w.-]+@[\w-]+\.[a-z]{2,}$",
    r"[^\s@]+@[^\s@]+\.[^\s@]+$",
    r"[\d\-]+x[\d\-]+x[\d\-]+x\d+$",
    "^([^\\s]\xa0|\xa0)+$",  # whitespace to both dialects, so the class leaves it out
    # A separator a run cannot take inside a repeated group ends the run there.
    r"\w+c\w+(?:-\w+)+c\w+$",
    r"^\w+(?:-\w+)+c\w+c\w+$",
    r"\w+c\w+(?:(?:-)\w)+c\w+$",  # also when the separator sits in a group of its own
    # A chain at its limit of long runs still has room for one optional atom.
    r".*foo.*bar.?$",
    r"^\w+c\w+c\w{1,4}c\w{1,4}$",
    r"\w+c\w{1,4}c\w{1,4}$",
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


def test_detector_closes_a_class_where_the_engine_does() -> None:
    """An escaped bracket is a member of its class, so the class keeps its other members."""
    # The class holds "]" and "x": it overlaps the "x" before it, not the "y".
    assert is_catastrophic(r"x+[\]x]+") is True
    assert is_catastrophic(r"y+[\]x]+") is False

    # An escaped backslash escapes nothing: the class ends at the bracket.
    assert is_catastrophic(r"[\\]+\\+") is True
    assert is_catastrophic(r"[\\]+a+") is False

    # A class that never closes is the literal bracket it opens with.
    assert is_catastrophic(r"\[+[+\]") is True
    assert is_catastrophic(r"x+[+\]") is False

    # The class reaches past an escaped bracket to the one that ends it.
    assert is_catastrophic(r"[\]a]y+[\]x]+") is False


@pytest.mark.parametrize("pattern", [")((", ")(()"])
def test_detector_reads_groups_behind_a_stray_closing_parenthesis(pattern: str) -> None:
    """Groups already matched up behind a stray parenthesis are not walked again."""
    assert is_catastrophic(pattern) is False


def test_detector_reads_many_escaped_brackets_in_linear_time() -> None:
    """Opening brackets ahead of a long run of escaped ones do not rescan it each."""
    pattern = "[" * 20_000 + r"\]" * 20_000

    start = time.perf_counter()
    is_catastrophic(pattern)
    assert time.perf_counter() - start < 10.0


def test_detector_refuses_patterns_too_costly_to_read() -> None:
    """A brace spanning nested groups is refused fast, not read quadratically."""
    nesting = 1000
    pattern = "(a{" * nesting + "}" + "x" * nesting + "){2}" * nesting

    # Timed on its own: tracing allocations slows the guard several times over.
    # The limit is wide on purpose: it tells a linear read from a quadratic one,
    # and a shared CI runner needed 2.3 seconds for what takes a fraction locally.
    start = time.perf_counter()
    assert is_catastrophic(pattern) is True
    assert time.perf_counter() - start < 10.0

    tracemalloc.start()
    try:
        is_catastrophic(pattern)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 32_000_000


@pytest.mark.parametrize("lead", ["", "x"])
def test_detector_charges_the_ambiguity_search_before_it_stores(lead: str) -> None:
    """A body with thousands of optional atoms is refused without queueing their pairs."""
    pattern = "(" + lead + "a?" * 2000 + "z){5}"

    tracemalloc.start()
    try:
        assert is_catastrophic(pattern) is True
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # Four million state pairs took close to half a gigabyte.
    assert peak < 64_000_000


def _few_paths(pattern: str) -> bool:
    """Whether the outermost repeated group gets the few-iterations allowance."""
    reader = _regex_safety._Reader(pattern)
    body, _, repeat = list(reader.repeated_groups())[-1]

    return _regex_safety._few_paths(body, repeat) is not None


@pytest.mark.parametrize(
    ("pattern", "few"),
    [
        ("(ab){4}", True),
        ("(ab){5}", False),  # past the few iterations
        ("(ab)+", False),
        ("(a?b?){4}", True),  # four ways, four times over: at the cap
        ("(a?b?c?){4}", False),
        (r"(^a\b(?=x)b$){2}", True),  # anchors and a lookaround add no way
        ("((?=x)?a){4}", True),  # an optional lookaround is two: taken or not
        ("((?=x)?(?=y)?(?=z)?a){4}", False),
        ("((?=x|x|x)a){4}", True),  # its body is tried once, whatever it holds
        ("((?=x)+a){2}", False),  # an open count of one has no bound either
        ("(a{64}b{0,3}){2}", True),  # one way per copy: only the count is open
        ("(a+b){2}", False),  # an unbounded repeat has no count to bound
        ("(" + "|".join("ab" for _ in range(300)) + "){2}", False),
        ("(a(?:b|b){9}){2}", False),  # two ways a copy, nine copies
        ("(a(?:b|b){2}){2}", True),
        ("(" + "(?:" * _MAX_GROUP_DEPTH + "a" + ")" * _MAX_GROUP_DEPTH + "){2}", False),
    ],
)
def test_few_iterations_allowance_counts_the_ways_through_one(
    pattern: str, *, few: bool
) -> None:
    """The allowance for a short repeat holds only while its paths stay few."""
    assert _few_paths(pattern) is few


@pytest.mark.parametrize(
    ("group", "copies", "refused"),
    [
        ("(?:a|a)", 16, False),  # two ways each: exactly the paths allowed
        ("(?:a|a)", 17, True),
        ("(?:a|[a])", 17, True),
        ("(?:|)", 17, True),  # two ways to match nothing
        ("(?=a)?", 17, True),  # a lookaround to take or to skip
        ("(?:a|a)?", 9, True),  # four ways each: the group or nothing
        ("(?:a|)?", 8, False),  # nothing, by the group or by skipping it
        ("(?:a|)?", 9, True),
        ("(?:(?=a))?", 16, False),  # a lookaround to take or to skip, wrapped
        ("(?:(?=a))?", 17, True),
        ("(a{0,3}a{0,3})", 4, False),  # sixteen ways each
        ("(a{0,3}a{0,3})", 5, True),
        ("(a{0,20}a{0,20})", 2, True),  # more ways than are counted, twice
        ("(?:a|b)", 40, False),  # one way each, however many
        ("(?:a|)", 40, False),
        ("(?:ab)?", 40, False),
        (r"(\d*)", 40, False),
        (r"(\d+|[a-z]+)", 40, False),
        ("(?=a)", 40, False),  # one count to try
        ("(?=a){2}", 40, False),
        ("(?=a){0,2}", 16, False),  # taken or skipped, whatever the count allows
        ("(?=a){0,2}", 17, True),
        ("(?!b)*", 17, True),
        ("(?:(?:a|a)x|(?:b|b)y|z)", 6, False),  # five ways each: they add up
        ("(?:(?:a|a)x|(?:b|b)y|z)", 7, True),
    ],
)
def test_detector_counts_ambiguous_groups_no_repeat_holds(
    group: str, copies: int, *, refused: bool
) -> None:
    """Ambiguous groups written out side by side multiply like a repeat of them."""
    assert is_catastrophic("^" + "-".join([group] * copies) + "$") is refused


@pytest.mark.parametrize(
    ("groups", "copies", "refused"),
    [
        ("(?:a|)", 16, False),  # like ``a?``: any of them may take the ``a``
        ("(?:a|)", 17, True),
        ("(?:a|ab)(?:b|)", 8, False),  # neither group alone, the pair of them
        ("(?:a|ab)(?:b|)", 9, True),
        ("(?:a|ab)^(?=x)(?:b|)", 9, True),  # nothing between them consumes
        ("(?:a|ab)-(?:b|)", 40, False),  # an atom between them keeps them apart
        ("(?:a|ab)(?:x)+(?:b|)", 40, False),  # and so does a repeated group
        ("(?:a|b)(?:c|d)", 40, False),  # touching, but one way through
    ],
)
def test_detector_judges_touching_groups_together(
    groups: str, copies: int, *, refused: bool
) -> None:
    """Groups with nothing between them can be ambiguous only as a pair."""
    assert is_catastrophic("^" + groups * copies + "$") is refused


@pytest.mark.parametrize(
    "pattern",
    ["^(?={}b)", "^(?!{}b)", "^(x(?={}b)a)", "^(?={}b)?"],
)
def test_detector_counts_ambiguous_groups_in_a_lookaround(pattern: str) -> None:
    """A lookaround's body runs as a pattern of its own, so its groups count."""
    assert is_catastrophic(pattern.format("(?:a|a)" * 15)) is False
    assert is_catastrophic(pattern.format("(?:a|a)" * 17)) is True


def test_detector_counts_the_costliest_alternative_of_unrepeated_groups() -> None:
    """Only one alternative is walked at a time, so they do not multiply."""
    alternatives = "|".join(f"(?:{char}|{char})" * 9 for char in "abc")

    assert is_catastrophic(alternatives) is False


def test_detector_counts_unrepeated_groups_with_the_short_repeats() -> None:
    """A short repeat and the groups outside any repeat spend from one budget."""
    quad = r"(?:[01]?[0-9][0-9]?\.){3}[01]?[0-9][0-9]?"

    assert is_catastrophic("^" + quad + "(?:a|a)" * 10 + "$") is False
    assert is_catastrophic("^" + quad + "(?:a|a)" * 11 + "$") is True


def test_detector_charges_a_repeat_inside_an_unrepeated_group_once() -> None:
    """A group around short repeats adds nothing to what the repeats spent."""
    repeats = "((a|a)){4}" * 3

    assert is_catastrophic("^" + repeats + "$") is False
    assert is_catastrophic("^(?:" + repeats + ")$") is False
    assert is_catastrophic("^(?:" + repeats + "((a|a)){4}((a|a)){4})$") is True


def test_detector_counts_ambiguous_groups_inside_an_unrepeated_group() -> None:
    """A group around the ambiguous ones does not hide how many there are."""
    assert is_catastrophic("^(" + "(?:a|a)" * 16 + ")$") is False
    assert is_catastrophic("^(" + "(?:a|a)" * 17 + ")$") is True


def test_unrepeated_groups_nested_too_deep_to_follow_fail_closed() -> None:
    """Past the depth the checks follow, the count is over the budget."""
    reader = _regex_safety._Reader("(a|a)")
    body = reader.body(0, len(reader.pattern))

    paths = _regex_safety._unrepeated_paths(
        reader, body, _MAX_GROUP_DEPTH, search=False
    )

    assert paths > _regex_safety._MAX_ALLOWED_PATHS


def test_detector_tells_a_list_of_words_from_an_ambiguous_group() -> None:
    """Lists of distinct words pass at any size; a word listed twice counts."""
    words = "|".join(f"word{index}" for index in range(2_000))
    twice = "(?:" + words + "|word7)"

    assert is_catastrophic(f"^(?:{words}) (?:{words}) (?:{words})$") is False
    assert is_catastrophic(f"^{twice} {twice}$") is True
    assert is_catastrophic(f"^(?:{words})" + "(?:a|a)" * 17 + "$") is True


def test_detector_counts_a_group_too_costly_to_search_as_ambiguous() -> None:
    """Past the search budget a group counts as its shape reads, not as free."""
    words = "|".join(f"[wW]ord{index}" for index in range(2_000))

    assert is_catastrophic(f"^(?:{words})$") is False
    assert is_catastrophic(f"^(?:{words}) (?:{words})$") is True


def test_detector_reads_unclosed_character_names_in_linear_time() -> None:
    """A long run of named escapes that never close is not searched to the end each time."""
    pattern = r"\N{" * 100_000

    start = time.perf_counter()
    is_catastrophic(pattern)
    assert time.perf_counter() - start < 10.0


def test_detector_reads_a_captured_group_of_negated_classes_once() -> None:
    """A capture of many negated classes that is not one character wide reads fast."""
    alternatives = ["[^a]"] * 20_000 + ["[^a]b"]
    pattern = "^(" + "|".join(alternatives) + r")\1$"

    start = time.perf_counter()
    is_catastrophic(pattern)
    assert time.perf_counter() - start < 2.0


def test_detector_reads_a_long_run_of_flags_once() -> None:
    """A long run of flag letters that never closes is read in linear time."""
    pattern = "[(?" + "i" * 200_000 + "!]"

    start = time.perf_counter()
    assert is_catastrophic(pattern) is False
    assert time.perf_counter() - start < 2.0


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
    ("quantifier", "low", "high"),
    [
        ("", 1, 1),
        ("*", 0, None),
        ("+", 1, None),
        ("?", 0, 1),
        ("{3}", 3, 3),
        ("{0}", 0, 0),
        ("{1,3}", 1, 3),
        ("{,3}", 0, 3),
        ("{2,}", 2, None),
        ("{,}", 0, None),
        ("{0,0}", 0, 0),
        ("{3,1}", 3, 3),  # the engine refuses it: read as the fixed count
        ("{007}", 7, 7),
        ("{x}", 1, 1),  # a brace that holds no number is a literal after the atom
        ("{}", 1, 1),
        ("{2", 1, 1),
    ],
)
def test_quantifier_reads_its_bounds(
    quantifier: str, low: int, high: int | None
) -> None:
    """A quantifier carries the fewest and most copies the ambiguity search spells out."""
    repeat = _body("a" + quantifier)[0][0].repeat

    assert (repeat.low, repeat.high) == (low, high)


def test_reader_refuses_a_body_past_the_item_budget() -> None:
    """The item budget holds by itself, whatever makes a body read that many items."""
    reader = _Reader("abc")
    reader._items_left = 2

    with pytest.raises(_PatternTooComplexError):
        reader.body(0, 3)


def test_boundary_check_catches_adjacent_runs_by_itself() -> None:
    """A body with adjacent overlapping runs is refused without the whole-pattern scan."""
    assert _repeat_boundary_merges(_body("a+a+b")) is True


def test_automaton_refuses_a_body_past_the_depth_cap() -> None:
    """Spelling out a body stops at the depth cap, whoever asks past it."""
    reader = _Reader("a")
    automaton = _Automaton(reader)

    with pytest.raises(_PatternTooComplexError):
        automaton.body(reader.body(0, 1), automaton.state(), _MAX_GROUP_DEPTH)


def test_reader_reads_a_literal_brace_as_the_next_atom() -> None:
    """A brace that is no quantifier is an atom of its own, with its own quantifier."""
    atoms = _body("a{+x}")[0]

    assert [atom.lead for atom in atoms] == ["a", "{", "x", "}"]
    assert [atom.quantified for atom in atoms] == [False, True, False, False]


def test_detector_caps_run_exposure_over_many_distinct_runs() -> None:
    """Thousands of distinct ``x*`` runs are judged fast, not one growing set per atom."""
    pattern = "".join(chr(0x100 + index) + "*" for index in range(4000))

    start = time.perf_counter()
    assert is_catastrophic(pattern) is True  # the capped exposure overlaps all
    assert time.perf_counter() - start < 1.0


def test_search_budget_stops_growing_with_the_pattern() -> None:
    """A long pattern gets the capped search budget, not one per character."""
    short = _Reader("(a|b)+")
    long = _Reader("(a|b)+" * 20_000)

    assert short._steps_left < long._steps_left == _MAX_STEP_BUDGET


def test_detector_refuses_a_long_pattern_past_the_search_budget() -> None:
    """A long pattern that needs more search than the cap allows is refused."""
    # Fifty alternatives behind one long prefix, repeated: some five thousand
    # characters, which a budget per character would still have searched out.
    alternatives = "|".join("a" * 100 + chr(0x100 + index) for index in range(50))

    assert is_catastrophic("(?:x(?:" + alternatives + "))+") is True


def test_detector_accepts_a_long_pattern_that_needs_little_search() -> None:
    """The cap is on the search, so a long list of words still passes."""
    words = "|".join(f"word{index}" for index in range(10_000))

    assert is_catastrophic("^(?:" + words + ")$") is False


def test_detector_refuses_patterns_too_costly_to_spell_out() -> None:
    """A tower of bounded repeats past the search budget is refused fast."""
    pattern = "(" * 18 + "ab" + "){2}" * 18

    start = time.perf_counter()
    assert is_catastrophic(pattern) is True
    assert time.perf_counter() - start < 2.0


@pytest.mark.parametrize(
    ("bound", "expected"),
    [
        # Past the digit limit of int(): zeros still read as a zero lower
        # bound, so the body is nullable; nines read as a count too large to
        # spell out, which the engine refuses to compile as well.
        ("0" * 5000, True),
        ("9" * 5000, True),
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


@pytest.mark.parametrize(
    "pattern",
    [
        "(?#x)a",
        "(?x)a b",
        "(?i-x:a)",
        r"(a)?(?(1)b|c)",
        "(?P<n>a)(?P=n)",
        "(?>a)",
        r"(?u:\w)",
    ],
)
def test_from_json_schema_refuses_syntax_the_guard_does_not_read(pattern: str) -> None:
    """Python-only syntax that hides what the pattern matches is refused at decode."""
    with pytest.raises(SchemaError, match="catastrophic"):
        p.from_json_schema({"type": "string", "pattern": pattern})


def test_from_json_schema_still_reads_an_ignore_case_flag() -> None:
    """``(?i)`` stays decodable, read with both cases folded together."""
    schema = p.from_json_schema({"type": "string", "pattern": "(?i)^[a-z]+$"})

    assert schema("AbC") == "AbC"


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


def _nested_list(depth: int, leaf: object) -> object:
    """Wrap ``leaf`` in ``depth`` single-item lists."""
    value = leaf
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize("keyword", ["const", "enum"])
@pytest.mark.parametrize("leaf", ["x", 1])
def test_from_json_schema_rejects_a_deep_literal(keyword: str, leaf: object) -> None:
    """A const or enum value nested past the depth cap is refused, not a RecursionError."""
    value = _nested_list(700, leaf)
    document = {keyword: value if keyword == "const" else [value]}

    with pytest.raises(SchemaError, match=f"'{keyword}' value nests deeper"):
        p.from_json_schema(document)


@pytest.mark.parametrize("keyword", ["const", "enum"])
def test_from_json_schema_literal_depth_cap_is_the_same_for_const_and_enum(
    keyword: str,
) -> None:
    """A literal nested exactly to the cap decodes under both keywords; one deeper does not."""
    at_the_cap = _nested_list(100, "x")
    p.from_json_schema({keyword: at_the_cap if keyword == "const" else [at_the_cap]})

    past_the_cap = _nested_list(101, "x")
    with pytest.raises(SchemaError, match=f"'{keyword}' value nests deeper"):
        p.from_json_schema(
            {keyword: past_the_cap if keyword == "const" else [past_the_cap]}
        )


def test_from_json_schema_checks_every_enum_member_for_depth() -> None:
    """A too-deep enum member is refused even after one that needs JSON equality."""
    with pytest.raises(SchemaError, match="'enum' value nests deeper"):
        p.from_json_schema({"enum": [1, _nested_list(700, "x")]})


@pytest.mark.parametrize("keyword", ["const", "enum"])
@pytest.mark.parametrize("leaf", ["x", 1])
def test_from_json_schema_refuses_a_literal_that_shares_its_way_to_a_huge_size(
    keyword: str, leaf: object
) -> None:
    """A literal holding one container on many paths is refused without walking each."""
    value: object = [leaf]
    for _ in range(60):
        value = [value, value]

    # Two to the sixtieth paths lead to the leaf: walking each would never end,
    # and so would printing the value in an error.
    with pytest.raises(
        SchemaError, match=f"'{keyword}' value holds the same container"
    ):
        p.from_json_schema({keyword: value if keyword == "const" else [value]})


@pytest.mark.parametrize("keyword", ["const", "enum"])
def test_from_json_schema_accepts_a_literal_with_modest_sharing(keyword: str) -> None:
    """A literal naming one small container a few times decodes and matches as usual."""
    shared = [1, 2]
    value = [shared, shared, {"again": shared}]
    schema = p.from_json_schema({keyword: value if keyword == "const" else [value]})

    assert schema([[1, 2], [1, 2], {"again": [1, 2]}]) == value
    with pytest.raises(p.MultipleInvalid):
        schema([[1, 2], [1, 2], {"again": [1, 3]}])


def test_from_json_schema_refuses_an_enum_whose_options_share_a_container() -> None:
    """Options sharing one container count as one expanded size, not each alone."""
    shared = ["x"] * 1000

    # No option repeats the container on its own; all of them together write it
    # out two hundred times.
    with pytest.raises(SchemaError, match="'enum' value holds the same container"):
        p.from_json_schema({"enum": [[index, shared] for index in range(200)]})


def test_from_json_schema_accepts_enum_options_with_modest_sharing() -> None:
    """Enum options naming one small container between them decode and match."""
    shared = [1, 2]
    schema = p.from_json_schema({"enum": [shared, {"again": shared}]})

    assert schema({"again": [1, 2]}) == {"again": [1, 2]}
    with pytest.raises(p.MultipleInvalid):
        schema({"again": [1, 3]})


def test_json_size_stops_before_queueing_more_than_the_limit() -> None:
    """A value past the limit is measured without queueing its wide levels."""
    value: list[object] = ["x"] * 90_000
    for _ in range(50):
        value = ["x"] * 90_000 + [value]

    tracemalloc.start()
    try:
        size = _json_size(value, 100_000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert size > 100_000
    # Queueing every level before counting it took tens of megabytes.
    assert peak < 4_000_000


def test_json_size_counts_a_value_that_fits_in_full() -> None:
    """A value within the limit still gets its exact size, keys included."""
    assert _json_size({"key": [1, "ab", {}]}, 100) == 9


@pytest.mark.parametrize("shallow_first", [True, False])
def test_from_json_schema_rejects_a_shared_container_reached_too_deep(
    *, shallow_first: bool
) -> None:
    """A container seen at a shallow depth is still refused where it sits too deep."""
    shared = _nested_list(60, "x")
    value = [shared, _nested_list(60, shared)]
    if not shallow_first:
        value.reverse()

    with pytest.raises(SchemaError, match="'const' value nests deeper"):
        p.from_json_schema({"const": value})


@pytest.mark.parametrize("keyword", ["const", "enum"])
def test_from_json_schema_accepts_a_shallow_nested_literal(keyword: str) -> None:
    """A const or enum value nested a few levels deep still decodes and matches."""
    value = _nested_list(5, 1)
    schema = p.from_json_schema({keyword: value if keyword == "const" else [value]})

    assert schema(value) == value
    with pytest.raises(p.MultipleInvalid):
        schema(_nested_list(5, True))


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


def test_self_behind_combinators_rejects_pathological_depth() -> None:
    """Deep data is refused cleanly when each level costs more stack than a bare Self."""
    # Alternating, so the combinators do not collapse into one.
    wrapped = p.All(p.Any(p.All(p.Any(p.Self))))
    schema = p.Schema({p.Required("v"): int, p.Optional("next"): wrapped})

    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        schema(_nested_data(5000))


def test_recursive_ref_behind_combinators_rejects_pathological_depth() -> None:
    """A decoded $ref wrapped in allOf and anyOf refuses deep data cleanly as well."""
    link = {"anyOf": [{"type": "null"}, {"allOf": [{"$ref": "#"}]}]}
    schema = p.from_json_schema(
        {
            "type": "object",
            "properties": {
                "v": {"type": "integer"},
                "next": {"allOf": [{"allOf": [link]}]},
            },
        },
    )

    # The ``anyOf`` reports its own failure, so only the error type is pinned.
    with pytest.raises(p.MultipleInvalid):
        schema(_nested_data(5000))


def test_recursion_guard_reports_a_stack_overflow_as_too_deep() -> None:
    """A RecursionError that gets through a guarded level leaves as Invalid."""
    with (
        pytest.raises(p.Invalid, match="nested too deeply") as caught,
        recursion_guard(),
    ):
        raise RecursionError

    assert isinstance(caught.value.__cause__, RecursionError)


def test_recursion_guard_leaves_a_stack_overflow_to_the_outermost_level() -> None:
    """An inner level passes a RecursionError on, so no branch retries the data."""

    def overflow_two_levels_deep() -> None:
        with recursion_guard():
            with pytest.raises(RecursionError), recursion_guard():
                raise RecursionError

            raise RecursionError

    with pytest.raises(p.Invalid, match="nested too deeply"):
        overflow_two_levels_deep()


def test_self_in_two_branches_rejects_pathological_depth_fast() -> None:
    """A stack overflow is not retried by the second branch of an Any."""
    wrapped = p.All(p.Any(p.All(p.Any(p.Self))))
    branches = p.Any(wrapped, wrapped)
    schema = p.Schema({p.Required("v"): int, p.Optional("next"): branches})

    start = time.perf_counter()
    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        schema(_nested_data(5000))
    assert time.perf_counter() - start < 10.0


def test_self_in_two_bare_branches_rejects_pathological_depth_fast() -> None:
    """Running out of depth is not retried by the second branch of an Any."""
    branches = p.Any(p.Self, p.Self)
    schema = p.Schema({p.Required("v"): int, p.Optional("next"): branches})

    # Retried at every level, this doubles per level and never finishes.
    start = time.perf_counter()
    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        schema(_nested_data(5000))
    assert time.perf_counter() - start < 10.0


def test_recursive_ref_in_two_branches_rejects_pathological_depth_fast() -> None:
    """A decoded anyOf of two references does not retry deep data either."""
    schema = p.from_json_schema(
        {
            "type": "object",
            "properties": {
                "v": {"type": "integer"},
                "next": {"anyOf": [{"$ref": "#"}, {"$ref": "#"}]},
            },
        },
    )

    start = time.perf_counter()
    with pytest.raises(p.MultipleInvalid, match="nested too deeply"):
        schema(_nested_data(5000))
    assert time.perf_counter() - start < 10.0


def test_too_deep_is_reported_where_the_recursion_starts() -> None:
    """The error names the outermost recursive level, which is the one that reports."""
    with pytest.raises(p.MultipleInvalid) as caught:
        _recursive_schema()(_nested_data(5000))

    assert caught.value.errors[0].path == ["next"]


def test_too_deep_is_not_rescued_by_a_later_branch() -> None:
    """A value one level past the budget is refused, also when a later branch fits it."""
    link = p.Any(p.Self, {"leaf": str})
    schema = p.Schema({p.Required("v"): int, p.Required("next"): link})
    budget = sys.getrecursionlimit() // 8

    def chain(levels: int) -> dict:
        value: dict = {"leaf": "ok"}
        for _ in range(levels):
            value = {"v": 1, "next": value}
        return value

    assert schema(chain(budget)) is not None

    # Self is tried on the leaf first, which is the level that runs out. The
    # leaf branch would take it, but trying on is what made deep data so slow.
    # The outermost Any reports its own failure, so only the type is pinned.
    with pytest.raises(p.MultipleInvalid):
        schema(chain(budget + 1))


def test_recursion_guard_reports_a_single_level_over_budget() -> None:
    """A level too costly for the whole budget has no outer level, so it reports."""
    with (
        pytest.raises(p.Invalid, match="nested too deeply"),
        recursion_guard(cost=10**9),
    ):
        pytest.fail("the guard let a level past the budget in")


_REF_NODE = {
    "type": "object",
    "properties": {"v": {"type": "integer"}, "next": {"$ref": "#/$defs/node"}},
}


def _deep_data_schemas() -> dict[str, p.Schema]:
    """Schemas that refuse a value because a recursive subschema accepts it."""
    tree = _recursive_schema()
    defs = {"node": _REF_NODE}
    ref = {"$ref": "#/$defs/node"}
    return {
        "not": p.from_json_schema({"not": ref, "$defs": defs}),
        "one_of": p.from_json_schema(
            {"oneOf": [ref, {"type": "object"}], "$defs": defs},
        ),
        "max_contains": p.from_json_schema(
            {
                "type": "array",
                "contains": ref,
                "minContains": 0,
                "maxContains": 0,
                "$defs": defs,
            },
        ),
        "some_of": p.Schema(p.SomeOf([tree, dict], min_valid=1, max_valid=1)),
    }


@pytest.mark.parametrize("name", ["not", "one_of", "max_contains", "some_of"])
@pytest.mark.parametrize("depth", [5, 5000])
def test_running_out_of_depth_does_not_pass_a_value(name: str, depth: int) -> None:
    """A value a recursive subschema would accept is refused at any depth."""
    schema = _deep_data_schemas()[name]
    value: object = _nested_data(depth)
    if name == "max_contains":
        value = [value]

    with pytest.raises(p.MultipleInvalid):
        schema(value)


def test_recursion_guard_leaves_other_errors_alone() -> None:
    """Any other error passes through a guarded level unchanged."""
    with pytest.raises(KeyError), recursion_guard():
        raise KeyError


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


def test_a_run_is_assumed_to_take_a_body_past_the_depth_cap() -> None:
    """Past the depth cap a run counts as going on through a group, not as ended."""
    body = _Reader("-").body(0, 1)

    assert _can_take(body, frozenset("a"), 0) is False
    assert _can_take(body, frozenset("a"), _MAX_GROUP_DEPTH) is True


def test_chain_walk_refuses_past_the_depth_cap() -> None:
    """The separated-runs walk refuses a group past its cap instead of guessing."""
    # The whole-pattern scan fails closed at the same depth first, so only a
    # direct call reaches this guard; it keeps the walk sound on its own.
    group = _body("(a+)")[0][0]
    with pytest.raises(_PatternTooComplexError):
        _chain_group(group, _NO_CHAIN, _MAX_GROUP_DEPTH)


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
