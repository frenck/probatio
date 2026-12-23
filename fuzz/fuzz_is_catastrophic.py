"""Atheris harness: fuzz the ReDoS guard.

``is_catastrophic`` decides whether an untrusted regular-expression ``pattern``
(from a JSON Schema) backtracks catastrophically, so it is itself a piece of
untrusted-input handling. It must always return a ``bool`` without raising, and
it must not hang on a crafted pattern (a self-inflicted denial of service).

The guard is also checked against the engine it protects. A pattern it accepts
is compiled the way the decoder compiles it and run over short strings that
repeat one unit, the shape that makes a backtracking engine blow up. A pattern
the guard should have refused then runs into the libFuzzer timeout, which is
how a hang of the guard itself surfaces as well. So run this with ``-timeout``
set to a few seconds, as the ``Fuzz`` workflow and ``just fuzz`` do; the
libFuzzer default of twenty minutes would hide both.

Run locally (needs the ``atheris`` package):
    python fuzz/fuzz_is_catastrophic.py -timeout=25
"""

import re
import sys
import warnings

import atheris

warnings.simplefilter("ignore", FutureWarning)

with atheris.instrument_imports():
    from probatio.codecs._regex_safety import is_catastrophic
    from probatio.codecs._shared import compile_ecma_pattern

# The pieces of a pattern, so the fuzzer builds groups, classes and quantifiers
# that parse instead of bouncing off a syntax error. The odd ones out (a brace
# that is no quantifier, an escaped bracket, a lookaround) are shapes the guard
# once misread.
_ATOMS = [
    "a",
    "a",
    "b",
    "x",
    "A",
    "[ab]",
    "[^b]",
    r"[\]a]",
    r"[^\]]",
    r"\w",
    r"\S",
    r"\s",
    r"\d",
    ".",
    r"\x61",
    "{",
    "}",
    "]",
    "-",
    ",",
    " ",
    r"\b",
    r"\1",
    "(?=a)",
    "(?!b)",
    "(?<=a)",
    "(?<!b)",
    "^",
    "$",
    "\u017f",
    "\u212a",
]
_QUANTIFIERS = [
    "",
    "",
    "",
    "*",
    "+",
    "?",
    "{2}",
    "{1,2}",
    "{0,2}",
    "{,2}",
    "{2,}",
    "{,}",
    "{65}",
    "{x}",
    "{",
    "{}",
    "*?",
    "+?",
    "??",
]
_OPENERS = ["(", "(?:", "(?i:", "(?=", "(?!"]
_PREFIXES = ["", "", "^", "(?i)", "(?i)^"]
_REPEATS = ["+", "*", "{2,}", "{8}", "{1,3}", ""]
_TAILS = ["$", "$", "!", r"\b$", ""]

# How long a string the engine is tried on. Long enough for an exponential
# pattern to run into the timeout, short enough that one the guard allows on
# purpose (a polynomial one) stays fast.
_TEXT_LENGTH = 40

# What the repeated unit ends in, to make the match fail at the very end and
# send the engine back through every way it had. No single ending fails every
# pattern: a negated class takes ``"\n!"`` and matches at once, where ``"]"``
# is the one character ``[^\]]`` refuses.
_ENDINGS = ["\n!", "]"]


def _atom(fdp, depth: int) -> str:
    """Build one atom with its quantifier; a group is an atom too."""
    quantifier = fdp.PickValueInList(_QUANTIFIERS)
    if depth < 2 and fdp.ConsumeIntInRange(0, 3) == 0:
        return fdp.PickValueInList(_OPENERS) + _body(fdp, depth + 1) + ")" + quantifier

    return fdp.PickValueInList(_ATOMS) + quantifier


def _body(fdp, depth: int) -> str:
    """Build the alternatives of a group."""
    alternatives = []
    for _ in range(fdp.ConsumeIntInRange(1, 3)):
        atoms = [_atom(fdp, depth) for _ in range(fdp.ConsumeIntInRange(1, 4))]
        alternatives.append("".join(atoms))

    return "|".join(alternatives)


def _pattern(fdp) -> str:
    """Build a repeated group from the grammar, or take raw text for the odd syntax."""
    if fdp.ConsumeIntInRange(0, 3) == 0:
        return fdp.ConsumeUnicodeNoSurrogates(256)

    return (
        fdp.PickValueInList(_PREFIXES)
        + fdp.PickValueInList(_OPENERS)
        + _body(fdp, 0)
        + ")"
        + fdp.PickValueInList(_REPEATS)
        + fdp.PickValueInList(_TAILS)
    )


def _units(fdp, pattern: str) -> list[str]:
    """Pick the units to repeat: the pattern's own characters, and a fuzzed one."""
    units = sorted({char for char in pattern if char.isalnum() or char in "{}]-, "})
    units = units[:8]

    fuzzed = fdp.ConsumeUnicodeNoSurrogates(4)
    if fuzzed:
        units.append(fuzzed)

    return units


def TestOneInput(data: bytes) -> None:  # noqa: N802 (atheris entry point)
    """Run the guard over a fuzzed pattern, then the engine over what it accepts."""
    fdp = atheris.FuzzedDataProvider(data)
    pattern = _pattern(fdp)

    result = is_catastrophic(pattern)

    if not isinstance(result, bool):  # pragma: no cover - a contract violation
        msg = f"is_catastrophic returned {type(result).__name__}, not bool"
        raise TypeError(msg)

    if result:
        return

    try:
        compiled = compile_ecma_pattern(pattern)
    except (re.error, ValueError, OverflowError):
        return  # The decoder refuses these as well; see ``_safe_pattern``.

    endings = [*_ENDINGS, fdp.ConsumeUnicodeNoSurrogates(2)]

    # A match that never ends here is a pattern the guard should have refused;
    # the libFuzzer timeout reports it.
    for unit in _units(fdp, pattern):
        repeated = unit * (_TEXT_LENGTH // len(unit))
        for ending in endings:
            compiled.search(repeated + ending)


def main() -> None:
    """Set up and run the fuzzer."""
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
