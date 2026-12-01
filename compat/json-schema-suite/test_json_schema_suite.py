"""Pin how ``from_json_schema`` fares on the official JSON-Schema-Test-Suite.

``conformance.py`` runs the suite per dialect and sorts every test into a
bucket. This file holds the run to ``expectations.json``:

- a crash or a wrong-accept is never allowed, pinned or not;
- the wrong-rejects (narrowings) must be exactly the pinned ones, each with a
  written reason;
- the refusal counts and the pass count must match the pinned numbers.

So any decoder change that moves a single test fails here, in either direction.
When the move is intended, regenerate with
``uv run --no-sync just json-schema-suite-update``, review the diff of
``expectations.json``, and write a reason on any new wrong-reject.

The suite is not vendored: ``fetch_suite.py`` checks it out first (the
``json-schema-suite`` recipe does both). It stays out of ``just test``, which
collects ``tests/`` only.
"""

from __future__ import annotations

from typing import Any

import pytest
from conformance import (
    DIALECTS,
    TESTS_DIR,
    DialectResult,
    expectations_from,
    load_expectations,
    run_suite,
    wrong_reject_reasons,
)
from fetch_suite import COMMIT

_REGENERATE = "regenerate with `uv run --no-sync just json-schema-suite-update`"


@pytest.fixture(scope="module")
def results() -> dict[str, DialectResult]:
    """The run of every dialect, once for the module."""
    if not TESTS_DIR.is_dir():
        pytest.fail(f"no suite at {TESTS_DIR}; run fetch_suite.py first")

    return run_suite()


@pytest.fixture(scope="module")
def expectations() -> dict[str, Any]:
    """The checked-in expectations."""
    return load_expectations()


def _lines(items: list[str]) -> str:
    """One indented line per item, for a failure message."""
    return "".join(f"\n    {item}" for item in items)


def test_expectations_match_the_pinned_commit(expectations: dict[str, Any]) -> None:
    """The expectations were generated from the commit fetch_suite.py checks out."""
    assert expectations["commit"] == COMMIT, (
        f"expectations.json is for {expectations['commit']}, "
        f"fetch_suite.py pins {COMMIT}; {_REGENERATE}"
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_nothing_crashes(results: dict[str, DialectResult], dialect: str) -> None:
    """No decode or validation raises anything but SchemaError or Invalid."""
    crashes = results[dialect].crashes
    assert not crashes, f"{len(crashes)} crashed under {dialect}:" + _lines(
        [f"{test_id}: {error}" for test_id, error in crashes]
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_nothing_is_wrongly_accepted(
    results: dict[str, DialectResult], dialect: str
) -> None:
    """No decoded schema accepts an instance the suite says is invalid."""
    accepted = results[dialect].wrong_accepts
    assert not accepted, (
        f"{len(accepted)} invalid instances accepted under {dialect} "
        "(the decoder widened what the document forbids):"
        + _lines([str(test_id) for test_id in accepted])
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_wrong_rejects_are_the_pinned_ones(
    results: dict[str, DialectResult],
    expectations: dict[str, Any],
    dialect: str,
) -> None:
    """The decoded schemas reject exactly the pinned valid instances."""
    pinned = set(wrong_reject_reasons(expectations, dialect))
    actual = set(results[dialect].wrong_rejects)

    moved = []
    if new := sorted(actual - pinned):
        moved.append(
            "Newly rejected valid instances (a narrowing):"
            + _lines([str(test_id) for test_id in new])
        )
    if gone := sorted(pinned - actual):
        moved.append(
            f"Pinned, but no longer wrongly rejected ({_REGENERATE}):"
            + _lines([str(test_id) for test_id in gone])
        )

    assert not moved, f"the wrong-rejects under {dialect} moved. " + " ".join(moved)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_refusals_match_the_pinned_counts(
    results: dict[str, DialectResult],
    expectations: dict[str, Any],
    dialect: str,
) -> None:
    """Each file refuses the pinned number of tests, for each refusal reason."""
    pinned = expectations["dialects"][dialect]["refused"]
    actual = expectations_from(results, {})["dialects"][dialect]["refused"]

    moved = [
        f"{file} / {reason}: pinned {pinned.get(file, {}).get(reason, 0)}, "
        f"now {actual.get(file, {}).get(reason, 0)}"
        for file in sorted(pinned.keys() | actual.keys())
        for reason in sorted(pinned.get(file, {}).keys() | actual.get(file, {}).keys())
        if pinned.get(file, {}).get(reason) != actual.get(file, {}).get(reason)
    ]
    assert not moved, f"the refusals under {dialect} moved ({_REGENERATE}):" + _lines(
        moved
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_pass_count_matches(
    results: dict[str, DialectResult],
    expectations: dict[str, Any],
    dialect: str,
) -> None:
    """The number of passing tests is the pinned one."""
    pinned = expectations["dialects"][dialect]["pass"]
    actual = results[dialect].passed
    assert actual == pinned, (
        f"{actual} tests pass under {dialect}, {pinned} are pinned; {_REGENERATE}"
    )


def test_every_wrong_reject_has_a_reason(expectations: dict[str, Any]) -> None:
    """Every pinned wrong-reject says, in words, why the decoder narrows there."""
    unnamed = [
        f"{dialect}: {test_id}"
        for dialect in DIALECTS
        for test_id, reason in wrong_reject_reasons(expectations, dialect).items()
        if not reason
    ]
    assert not unnamed, (
        "pinned wrong-rejects without a reason; write one in expectations.json:"
        + _lines(unnamed)
    )
