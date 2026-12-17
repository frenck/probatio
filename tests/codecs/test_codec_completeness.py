"""The codec completeness matrix: every public building block, through every encoder.

Each row of ``codec_rows.ROWS`` is rendered by ``to_json_schema``, ``to_openapi``
(3.0 and 3.1) and ``to_field_list``, and each rendering is classified against
what the schema accepts (see ``codec_matrix`` for the classes). The classes are
pinned in ``codec_expectations.json``, so a change in how any building block
renders shows up here as a named cell, not as a surprise downstream.

A document narrower than its schema rejects a value the schema accepts. That is
allowed only for a named reason from ``codec_matrix.REASONS``: the document
describes the values to send, not every value the schema will take (see "What
the document describes" in the JSON Schema guide).

The codec coverage reference page in the docs is generated from the same
expectations (``codec_page``), and a test here pins it to them.

When a test here fails: add a row for a new public name in ``codec_rows.py``,
regenerate with ``uv run --no-sync just codec-matrix``, review the diff of
``codec_expectations.json``, and name the reason on any cell that is narrower.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest

import probatio
from tests.codecs.codec_matrix import (
    ENCODERS,
    NARROWER_CLASSES,
    REASONS,
    compute_matrix,
    expectations_from,
    load_expectations,
)
from tests.codecs.codec_page import PAGE_PATH, render_page
from tests.codecs.codec_rows import NOT_A_SCHEMA_NODE, ROWS

# How many narrow values, and how much of the document, a failure message shows.
_SHOWN_VALUES = 4
_SHOWN_DOCUMENT = 200


@pytest.fixture(scope="module")
def matrix() -> dict[str, dict[str, Any]]:
    """The computed matrix, once for the module."""
    return compute_matrix()


def _describe(cell: dict[str, Any]) -> str:
    """The narrow values and the document of a computed cell, for a failure message."""
    narrow = cell.get("narrow")
    if not narrow:
        return ""

    values = ", ".join(repr(value) for value in narrow[:_SHOWN_VALUES])
    document = json.dumps(cell.get("document"), default=repr)[:_SHOWN_DOCUMENT]
    return f"\n      narrow on: {values}\n      document: {document}"


def test_matrix_matches_expectations(matrix: dict[str, dict[str, Any]]) -> None:
    """Every cell renders in the class, and with the strict result, it is pinned to."""
    expected = load_expectations()
    actual = expectations_from(matrix, expected)
    differences = [
        f"{identifier}: pinned, but no such row"
        for identifier in sorted(expected.keys() - actual.keys())
    ]
    differences += [
        f"{identifier}: new row, not pinned yet"
        for identifier in sorted(actual.keys() - expected.keys())
    ]

    for identifier in sorted(actual.keys() & expected.keys()):
        actual_row, expected_row = actual[identifier], expected[identifier]

        # Reasons are not computed; the reasons test checks them in the file.
        keys = {
            key
            for key in actual_row.keys() | expected_row.keys()
            if not key.endswith("_reason")
        }
        for key in sorted(keys):
            if actual_row.get(key) == expected_row.get(key):
                continue

            encoder = key.removesuffix("_strict")
            detail = (
                _describe(matrix[identifier][encoder]) if encoder in ENCODERS else ""
            )
            differences.append(
                f"{identifier} [{key}]: {expected_row.get(key)} -> {actual_row.get(key)}{detail}"
            )

    assert not differences, (
        "The codec matrix changed. If intended, run `uv run --no-sync just codec-matrix`"
        " and name the reason on every narrower cell.\n  " + "\n  ".join(differences)
    )


def test_every_public_building_block_has_a_row() -> None:
    """Every public name that builds a schema has at least one row in the matrix."""
    missing = []

    for name in sorted(probatio.__all__):
        # The error surface (the exceptions, and ``Location`` in their paths)
        # reports on validation; it never builds a schema.
        value = getattr(probatio, name)
        if getattr(value, "__module__", None) == "probatio.error":
            continue

        if inspect.isclass(value) and issubclass(value, Exception):
            continue

        if name in NOT_A_SCHEMA_NODE or ROWS.get(name):
            continue

        missing.append(name)

    assert not missing, (
        f"Add a row to tests/codecs/codec_rows.py for: {', '.join(missing)}"
    )


def test_narrower_cells_name_a_reason() -> None:
    """Every narrower cell names a reason from the closed set; no other cell has one."""
    problems: list[str] = []

    for identifier, entry in sorted(load_expectations().items()):
        for encoder in ENCODERS:
            key = f"{encoder}_reason"
            narrower = entry[encoder] in NARROWER_CLASSES

            if narrower and entry.get(key) not in REASONS:
                problems.append(
                    f"{identifier} [{encoder}]: {entry.get(key)!r} is not one of {sorted(REASONS)}"
                )
            elif not narrower and key in entry:
                problems.append(
                    f"{identifier} [{encoder}]: {entry[encoder]}, yet it names a reason"
                )

    assert not problems, "\n".join(problems)


def test_coverage_page_mirrors_the_expectations() -> None:
    """The codec coverage reference page is exactly what the expectations generate.

    The page is generated, not written: a hand edit, or a changed expectation
    without a regenerated page, fails here instead of shipping a page that says
    something the encoders no longer do.
    """
    assert PAGE_PATH.read_text(encoding="utf-8") == render_page(load_expectations()), (
        "The codec coverage page is out of date; run `uv run --no-sync just codec-matrix`."
    )
