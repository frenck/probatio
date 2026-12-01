"""Check the parsing and pin resolution of the Home Assistant Core differential.

The differential itself needs a Core checkout and most of an hour, so it runs
nightly, not here. What can go wrong without one is the reading of pytest's
output and of Core's pin: a parser that misses a failure line makes every
comparison come out clean. These tests hold that part down.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from core_differential import (
    RunResult,
    format_report,
    parse_failures,
    parse_summary,
    resolve_pinned_version,
    slice_integrations,
)

if TYPE_CHECKING:
    from pathlib import Path

_PYTEST_OUTPUT = """\
........................................................................ [ 50%]
.........F..........E................................................... [100%]
=========================== short test summary info ============================
FAILED tests/helpers/test_config_validation.py::test_string - AssertionError: assert 'a' == 'b'
FAILED tests/components/knx/test_init.py::test_setup[with - dash]
FAILED tests/components/knx/test_light.py::test_light[a - b] - AssertionError: [x]
ERROR tests/components/mcp/test_init.py::test_setup - RuntimeError: boom
ERROR tests/components/zwave_js/test_light.py - ModuleNotFoundError: No module named 'zwave_js_server'
ERROR tests/helpers/test_config_validation.py::test_string - teardown failed
2 failed, 140 passed, 8 xfailed, 3 errors in 9.58s
"""


def test_parse_failures_reads_every_failed_and_errored_node() -> None:
    """Every FAILED and ERROR line becomes an entry keyed by its node id."""
    failures = parse_failures(_PYTEST_OUTPUT)

    assert failures == {
        "tests/helpers/test_config_validation.py::test_string": "FAILED, ERROR",
        "tests/components/knx/test_init.py::test_setup[with - dash]": "FAILED",
        "tests/components/knx/test_light.py::test_light[a - b]": "FAILED",
        "tests/components/mcp/test_init.py::test_setup": "ERROR",
        "tests/components/zwave_js/test_light.py": "ERROR",
    }


def test_parse_failures_ignores_progress_and_summary() -> None:
    """Output without a short summary yields no failures."""
    assert parse_failures("....\n3 passed in 0.10s\n") == {}


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (_PYTEST_OUTPUT, "2 failed, 140 passed, 8 xfailed, 3 errors in 9.58s"),
        ("== 3 passed in 0.10s ==\n", "3 passed in 0.10s"),
        ("1 passed in 919.58s (0:15:19)\n", "1 passed in 919.58s (0:15:19)"),
        ("no tests ran in 0.01s\n", "no tests ran in 0.01s"),
        ("Interrupted: 1 error during collection\n", ""),
    ],
)
def test_parse_summary(output: str, expected: str) -> None:
    """The closing summary line is found, with or without the = padding."""
    assert parse_summary(output) == expected


def test_resolve_pinned_version_prefers_the_constraints(tmp_path: Path) -> None:
    """The constraint file wins over the pyproject dependency."""
    (tmp_path / "homeassistant").mkdir()
    (tmp_path / "homeassistant" / "package_constraints.txt").write_text(
        "propcache==0.4.1\nprobatio==0.13.0\nprobatio-extra==9.9\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["probatio==0.12.0"]\n'
    )

    assert resolve_pinned_version(tmp_path) == "0.13.0"


def test_resolve_pinned_version_falls_back_to_pyproject(tmp_path: Path) -> None:
    """Without a constraint, the pyproject dependency pin is used."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["aiohttp==3.13.0", "probatio==0.12.0"]\n'
    )

    assert resolve_pinned_version(tmp_path) == "0.12.0"


def test_resolve_pinned_version_without_a_pin(tmp_path: Path) -> None:
    """A checkout that does not pin Probatio stops the run."""
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["probatio"]\n')

    with pytest.raises(SystemExit, match="No `probatio==` pin"):
        resolve_pinned_version(tmp_path)


def test_format_report_lists_every_section() -> None:
    """The report carries both summaries and every list, counted."""
    report = format_report(
        pinned_version="0.13.0",
        results={
            "pinned (0.13.0)": RunResult(0, {}, "10 passed in 1.00s"),
            "HEAD": RunResult(1, {"tests/a.py::test_b": "FAILED"}, "1 failed"),
        },
        new=["tests/a.py::test_b"],
        unconfirmed=[],
        fixed=[],
        skipped=["tests/components/gone"],
    )

    assert "| HEAD | 1 failed | 1 |" in report
    assert "## New failures (break on HEAD, pass on the pinned release): 1" in report
    assert "- `tests/a.py::test_b`" in report
    assert "## Slice paths missing from this Core checkout: 1" in report


def test_slice_integrations_keeps_only_component_directories() -> None:
    """Helper test files are left out; each component directory names one."""
    paths = [
        "tests/helpers/test_selector.py",
        "tests/test_config.py",
        "tests/components/knx",
        "tests/components/mcp_server",
    ]

    assert slice_integrations(paths) == ["knx", "mcp_server"]


@pytest.mark.parametrize(
    ("result", "completed"),
    [
        (RunResult(0, {}, "3 passed in 0.10s"), True),
        (RunResult(1, {"tests/a.py::test_b": "FAILED"}, "1 failed in 0.10s"), True),
        (RunResult(1, {}, ""), False),
        (RunResult(2, {}, "1 error in 0.10s"), False),
        (RunResult(None, {}, "timed out"), False),
    ],
)
def test_run_result_completed(result: RunResult, completed: bool) -> None:  # noqa: FBT001
    """Only a pytest exit of 0 or 1 that printed its summary counts as finished."""
    assert result.completed is completed
