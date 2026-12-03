"""Run ``from_json_schema`` against the JSON-Schema-Test-Suite, and pin the verdicts.

For each dialect (draft 7, 2019-09, 2020-12), every test case the suite marks as
compatible with it is decoded with ``from_json_schema``, and each of its tests
validates its instance with the result. Every test lands in one bucket:

- ``pass``: the decoded schema agrees with the suite;
- ``wrong-accept``: it accepted an instance the suite says is invalid (a
  widening: the decoder let through what the document forbids);
- ``wrong-reject``: it rejected an instance the suite says is valid (a
  narrowing);
- ``refused``: ``from_json_schema`` raised ``SchemaError``. The decoder fails
  closed on what it cannot honor, by design, so this is not a failure;
- ``crash``: anything else escaped, the decode or the validation, including a
  ``RecursionError``.

The required tests run, ``validation/tests/*.json``, plus the optional files in
``OPTIONAL_FILES``; the rest of ``optional/`` and ``proposals/`` do not. A test
case tagged ``format-assertion`` is skipped: each is a typeless ``{"format": ...}``, which the decoder reads as an annotation, the
default 2019-09 and 2020-12 require and draft 7 allows. (Beside ``type: string``
it asserts the formats it recognizes; the required tests never put one there.)
``format-annotation`` cases run like any other.

The verdicts are pinned in ``expectations.json`` (see ``test_json_schema_suite.py``).
Regenerate them after an intended decoder change with
``uv run --no-sync just json-schema-suite-update``. That keeps every reason
already written for a wrong-reject and leaves ``null`` on a new one, which the
test refuses until someone names it. Run without arguments, this prints the
numbers per dialect.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fetch_suite import CHECKOUT, COMMIT

from probatio import Invalid, SchemaError, from_json_schema

TESTS_DIR = CHECKOUT / "validation" / "tests"
EXPECTATIONS_PATH = Path(__file__).with_name("expectations.json")

# Optional files that run beside the required ones. ``ecmascript-regex`` pins
# that a decoded ``pattern`` reads the ECMA-262 way (an ASCII ``\d``, say), as
# every JSON Schema validator does.
OPTIONAL_FILES = ("optional/ecmascript-regex.json",)

# The dialects under test, by the release number the suite's ``compatibility``
# property uses for them.
DIALECTS = {"draft7": 7, "draft2019-09": 2019, "draft2020-12": 2020}

# A refusal message, mapped to a short reason label by the first needle it
# contains. Order matters: a generic needle sits below the specific ones.
_REFUSAL_REASONS = (
    ("keyword(s) not supported", "unsupported-keyword"),
    ("only local JSON pointers", "non-local-$ref"),
    ("cannot resolve JSON pointer", "unresolvable-pointer"),
    ("names no '$anchor'", "missing-anchor"),
    ("declared more than once", "duplicate-anchor"),
    ("nested '$id'", "embedded-anchor"),
    ("catastrophic", "regex-safety"),
    ("positional list form", "items-array-form"),
    ("dependentRequired", "dependentRequired-other"),
    ("must be a non-negative integer", "non-integer-count"),
    ("not a valid regular expression", "regex-not-python"),
    ("nests deeper", "depth-limit"),
    ("propertyNames", "propertyNames-unusable"),
    ("malformed", "malformed-catchall"),
    ("MultipleOf", "multipleOf-non-integer"),
    ("multipleOf", "multipleOf-not-above-zero"),
    ("must be a number", "non-numeric-bound"),
    ("requires", "draft4-boolean-exclusive"),
)

# How much of an unmatched refusal message its "other" label keeps.
_OTHER_PREFIX = 60

_CONSTRAINT = re.compile(r"\s*(<=|=)?\s*(\d+)\s*")


@dataclass(frozen=True, order=True)
class SuiteTestId:
    """One test of the suite: its file, its test case, and its own description."""

    file: str
    case: str
    test: str

    def __str__(self) -> str:
        """Render as ``file / case / test``, for a failure message."""
        return f"{self.file} / {self.case} / {self.test}"


@dataclass
class DialectResult:
    """The verdicts of one dialect's run."""

    passed: int = 0
    wrong_accepts: list[SuiteTestId] = field(default_factory=list)
    wrong_rejects: list[SuiteTestId] = field(default_factory=list)
    crashes: list[tuple[SuiteTestId, str]] = field(default_factory=list)
    # File, then refusal reason, to the number of tests refused for it.
    refusals: dict[str, Counter[str]] = field(
        default_factory=lambda: defaultdict(Counter)
    )
    skipped: int = 0
    # Bucket to the number of tests, for the cases that carry externalSchemas.
    external: Counter[str] = field(default_factory=Counter)


def is_compatible(compatibility: str | None, release: int) -> bool:
    """Whether a test case applies to a release, per the suite's isCompatible.

    The pseudocode lives in the suite's ``validation/README.md``. Releases
    compare as plain numbers (7 < 2019 < 2020 < 9999), and the loop stops at the
    first constraint whose release is not below the one under test.
    """
    if not compatibility:
        return True

    valid = True
    for constraint in compatibility.split(","):
        match = _CONSTRAINT.fullmatch(constraint)
        if match is None:
            message = f"unreadable compatibility constraint: {compatibility!r}"
            raise ValueError(message)

        operator, version = match.group(1) or "", int(match.group(2))
        if operator == "<=":
            valid = release <= version
        elif operator == "=":
            valid = release == version
        else:
            valid = release >= version

        if release <= version:
            break

    return valid


def refusal_reason(message: str) -> str:
    """The short reason label for a ``SchemaError`` message."""
    for needle, label in _REFUSAL_REASONS:
        if needle in message:
            return label

    return f"other: {message[:_OTHER_PREFIX]}"


def _accepts(validator: Any, instance: Any) -> bool:
    """Whether the decoded validator accepts the instance."""
    try:
        validator(copy.deepcopy(instance))
    except Invalid:
        return False

    return True


def run_dialect(tests_dir: Path, release: int) -> DialectResult:
    """Run every compatible test case of the suite for one release."""
    result = DialectResult()

    optional = [tests_dir / name for name in OPTIONAL_FILES]
    for path in [*sorted(tests_dir.glob("*.json")), *optional]:
        # A required file goes by its name, an optional one by its path too.
        file = path.relative_to(tests_dir).with_suffix("").as_posix()
        document = json.loads(path.read_text(encoding="utf-8"))
        for case in document["tests"]:
            if not is_compatible(case.get("compatibility"), release):
                continue

            tests = case["tests"]
            if "format-assertion" in case.get("tags", []):
                result.skipped += len(tests)
                continue

            buckets = _run_case(file, case, result)
            if case.get("externalSchemas"):
                result.external.update(buckets)

    return result


def _run_case(file: str, case: dict[str, Any], result: DialectResult) -> list[str]:
    """Run one test case into the result, and return the bucket of each test."""
    tests = case["tests"]
    ids = [
        SuiteTestId(file, case["description"], test["description"]) for test in tests
    ]

    # Both the decode and the validation get a copy: neither may change the
    # suite's data under the next dialect's run.
    try:
        validator = from_json_schema(copy.deepcopy(case["schema"]))
    except SchemaError as error:
        result.refusals[file][refusal_reason(str(error))] += len(tests)
        return ["refused"] * len(tests)
    except Exception as error:  # noqa: BLE001
        crash = f"decode raised {type(error).__name__}: {error}"
        result.crashes.extend((test_id, crash) for test_id in ids)
        return ["crash"] * len(tests)

    buckets = []
    for test_id, test in zip(ids, tests, strict=True):
        try:
            accepted = _accepts(validator, test["data"])
        except Exception as error:  # noqa: BLE001
            result.crashes.append(
                (test_id, f"validation raised {type(error).__name__}: {error}")
            )
            buckets.append("crash")
            continue

        if accepted == test["valid"]:
            result.passed += 1
            buckets.append("pass")
        elif accepted:
            result.wrong_accepts.append(test_id)
            buckets.append("wrong-accept")
        else:
            result.wrong_rejects.append(test_id)
            buckets.append("wrong-reject")

    return buckets


def run_suite(tests_dir: Path = TESTS_DIR) -> dict[str, DialectResult]:
    """Run every dialect, keyed by dialect name.

    A missing or empty checkout is refused: run on nothing, every count would
    be zero, and ``--update`` would write that over the pinned expectations,
    reasons and all.
    """
    if not any(tests_dir.glob("*.json")):
        message = (
            f"no suite test files in {tests_dir}; fetch the suite first "
            "(uv run --no-sync python compat/json-schema-suite/fetch_suite.py)"
        )
        raise FileNotFoundError(message)

    return {name: run_dialect(tests_dir, release) for name, release in DIALECTS.items()}


def wrong_reject_reasons(
    expectations: dict[str, Any], dialect: str
) -> dict[SuiteTestId, str | None]:
    """The pinned wrong-rejects of a dialect, each with its reason."""
    pinned = expectations["dialects"].get(dialect, {}).get("wrong-reject", {})
    return {
        SuiteTestId(file, case, test): reason
        for file, cases in pinned.items()
        for case, tests in cases.items()
        for test, reason in tests.items()
    }


def expectations_from(
    results: dict[str, DialectResult], previous: dict[str, Any]
) -> dict[str, Any]:
    """Build the expectations for a run, keeping every reason already written."""
    dialects: dict[str, Any] = {}
    for dialect, result in results.items():
        reasons = wrong_reject_reasons(previous, dialect) if previous else {}

        wrong_rejects: dict[str, dict[str, dict[str, str | None]]] = {}
        for test_id in result.wrong_rejects:
            cases = wrong_rejects.setdefault(test_id.file, {})
            cases.setdefault(test_id.case, {})[test_id.test] = reasons.get(test_id)

        dialects[dialect] = {
            "pass": result.passed,
            "refused": {file: dict(counts) for file, counts in result.refusals.items()},
            "wrong-reject": wrong_rejects,
        }

    return {"commit": COMMIT, "dialects": dialects}


def load_expectations() -> dict[str, Any]:
    """The checked-in expectations."""
    expectations: dict[str, Any] = json.loads(
        EXPECTATIONS_PATH.read_text(encoding="utf-8")
    )
    return expectations


def write_expectations(expectations: dict[str, Any]) -> None:
    """Write the expectations file, keys sorted, in the form prettier keeps."""
    text = json.dumps(expectations, indent=2, sort_keys=True, ensure_ascii=False)
    EXPECTATIONS_PATH.write_text(text + "\n", encoding="utf-8")


def _summary(results: dict[str, DialectResult]) -> str:
    """The numbers per dialect, for the terminal."""
    lines = []
    for dialect, result in results.items():
        reasons: Counter[str] = Counter()
        for counts in result.refusals.values():
            reasons.update(counts)

        lines += [
            (
                f"{dialect}: pass={result.passed} "
                f"wrong-accept={len(result.wrong_accepts)} "
                f"wrong-reject={len(result.wrong_rejects)} "
                f"refused={sum(reasons.values())} crash={len(result.crashes)} "
                f"skipped (format-assertion)={result.skipped}"
            ),
            f"  refused by reason: {dict(reasons.most_common())}",
            f"  cases with externalSchemas: {dict(sorted(result.external.items()))}",
        ]

    return "\n".join(lines)


def main(arguments: list[str]) -> int:
    """Print the numbers per dialect, or regenerate the expectations (``--update``)."""
    if arguments not in ([], ["--update"]):
        print("usage: python conformance.py [--update]")  # noqa: T201
        return 2

    results = run_suite()
    print(_summary(results))  # noqa: T201
    if not arguments:
        return 0

    # A crash or a wrong-accept is never pinned: the test refuses both outright,
    # so an expectations file that recorded them would only hide the failure.
    unpinnable = [
        f"{dialect}: {kind} {test}"
        for dialect, result in results.items()
        for kind, tests in (
            ("crash", [test_id for test_id, _ in result.crashes]),
            ("wrong-accept", result.wrong_accepts),
        )
        for test in tests
    ]
    if unpinnable:
        print("Not written; fix these first:", *unpinnable, sep="\n  ")  # noqa: T201
        return 1

    previous = load_expectations() if EXPECTATIONS_PATH.exists() else {}
    write_expectations(expectations_from(results, previous))
    print(f"Wrote {EXPECTATIONS_PATH.name}.")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
