"""Pytest plugin: write each test's outcome to a JSON lines file.

``core_differential.py`` loads this into Home Assistant Core's own pytest with
``-p differential_report``, this directory on ``PYTHONPATH``, so nothing gets
installed into the Core virtualenv. Reading pytest's terminal output instead
would mean guessing where a node id ends; this file holds the exact ``nodeid``.

The file named by ``PROBATIO_DIFFERENTIAL_REPORT`` gets one line per reported
phase that matters:

- every ``call`` phase, and every ``setup`` or ``teardown`` phase that did not
  pass: ``{"nodeid", "phase", "outcome"}`` with the outcome one of ``passed``,
  ``failed``, ``error``, ``skipped``, ``xfailed`` or ``xpassed``;
- every module that failed to collect: phase ``collect``, outcome ``error``;
- every module skipped whole at collection (a module-level ``pytest.skip`` or
  ``importorskip``): phase ``collect``, outcome ``skipped``;
- one closing line: ``{"session": true, "exitstatus": ..., "counts": ...}``,
  the counts being the lines above by outcome (a test whose call fails and
  whose teardown errors counts once for each).

Only the controlling process writes. Under pytest-xdist the workers send their
reports to it, failed collections included, so the file is complete either
way. Every line is flushed as it is written, so a run that gets killed still
leaves what it got through.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

ENVIRONMENT_VARIABLE = "PROBATIO_DIFFERENTIAL_REPORT"

_report: IO[str] | None = None
_counts: Counter[str] = Counter()


def _write(line: dict[str, Any]) -> None:
    """Append one JSON line to the report, if this process writes one."""
    if _report is None:
        return

    _report.write(json.dumps(line) + "\n")
    _report.flush()


def _outcome(report: pytest.TestReport) -> str:
    """Name the outcome of one phase the way the differential compares it."""
    expected_failure = hasattr(report, "wasxfail")
    if report.failed:
        return "failed" if report.when == "call" else "error"
    if report.skipped:
        return "xfailed" if expected_failure else "skipped"
    return "xpassed" if expected_failure else "passed"


def pytest_configure(config: pytest.Config) -> None:
    """Open the report in the controlling process; xdist workers skip it."""
    global _report  # noqa: PLW0603

    _counts.clear()
    path = os.environ.get(ENVIRONMENT_VARIABLE)
    if path and not hasattr(config, "workerinput"):
        _report = open(path, "w", encoding="utf-8")  # noqa: SIM115, PTH123


def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Record a module (or other collector) that failed to collect or skipped.

    A skipped module leaves no test behind, so without this line its tests
    would look like they are gone from the slice.
    """
    if report.failed:
        _counts["collection errors"] += 1
        _write({"nodeid": report.nodeid, "phase": "collect", "outcome": "error"})
    elif report.skipped:
        _counts["collection skips"] += 1
        _write({"nodeid": report.nodeid, "phase": "collect", "outcome": "skipped"})


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Record the call phase, and any setup or teardown that did not pass."""
    outcome = _outcome(report)
    if report.when != "call" and outcome == "passed":
        return

    _counts[outcome] += 1
    _write({"nodeid": report.nodeid, "phase": report.when, "outcome": outcome})


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Write the closing line with the exit status and counts, then close."""
    global _report  # noqa: PLW0603

    _write({"session": True, "exitstatus": int(exitstatus), "counts": _counts})
    if _report is not None:
        _report.close()
        _report = None
