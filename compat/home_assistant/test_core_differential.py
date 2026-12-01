"""Check the reading, comparing and exit statuses of the Core differential.

The differential itself needs a Core checkout and most of an hour, so it runs
nightly, not here. What can go wrong without one is the reading of the
plugin's report, the comparison of the two sides, and the exit status: a
mistake there makes every comparison come out clean, or every flake red.
These tests hold that part down, with a stand-in for the pytest runs.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import core_differential
import pytest
from core_differential import (
    EXIT_CLEAN,
    EXIT_INCOMPLETE,
    EXIT_NEW_FAILURES,
    Runner,
    RunResult,
    Side,
    compare,
    parse_report,
    resolve_pinned_version,
    settle,
    slice_integrations,
)

pytest_plugins = ["pytester"]

_BRACKET_NODE = "tests/helpers/test_x.py::test_value[a] - b]"


def _report(*entries: dict[str, Any], exit_status: int | None = 1) -> str:
    """Build the plugin's JSON lines, closing line included unless None."""
    lines = [json.dumps(entry) for entry in entries]
    if exit_status is not None:
        lines.append(json.dumps({"session": True, "exitstatus": exit_status}))
    return "\n".join(lines) + "\n"


def _test(node: str, outcome: str, phase: str = "call") -> dict[str, Any]:
    """One test phase line, as the plugin writes it."""
    return {"nodeid": node, "phase": phase, "outcome": outcome}


def _result(exit_status: int | None = 1, **outcomes: str) -> RunResult:
    """A run result with test outcomes keyed by short node names."""
    return RunResult(exit_status, {f"t.py::{name}": o for name, o in outcomes.items()})


def test_parse_report_keeps_exact_node_ids() -> None:
    """A node id holding brackets, a " - " and a "]" comes through whole."""
    result = parse_report(_report(_test(_BRACKET_NODE, "failed")))

    assert result.outcomes == {_BRACKET_NODE: "failed"}
    assert result.broken(_BRACKET_NODE)


def test_parse_report_takes_the_worst_phase() -> None:
    """A call that passed with a teardown that errored is an error."""
    result = parse_report(
        _report(_test("t.py::a", "passed"), _test("t.py::a", "error", "teardown"))
    )

    assert result.outcomes == {"t.py::a": "error"}


def test_parse_report_records_collection_errors() -> None:
    """A module that failed to collect is broken, but is not a test that ran."""
    result = parse_report(
        _report({"nodeid": "tests/m.py", "phase": "collect", "outcome": "error"})
    )

    assert result.broken("tests/m.py")
    assert result.completed
    assert not result.ran_tests


def test_parse_report_without_closing_line() -> None:
    """A run killed before the closing line, cut mid-line, is not completed."""
    text = _report(_test("t.py::a", "passed"), exit_status=None) + '{"nodeid": "t.p'
    result = parse_report(text)

    assert result.outcomes == {"t.py::a": "passed"}
    assert not result.completed


@pytest.mark.parametrize(
    ("result", "completed", "ran_tests"),
    [
        (_result(0, a="passed"), True, True),
        (_result(1, a="failed"), True, True),
        (_result(1), True, False),
        (_result(0, a="skipped"), True, False),
        (_result(2, a="passed"), False, True),
        (_result(None, a="passed"), False, True),
    ],
)
def test_run_result_completion(
    result: RunResult,
    completed: bool,  # noqa: FBT001
    ran_tests: bool,  # noqa: FBT001
) -> None:
    """Only exit 0 or 1 completes; only a non-skipped test counts as ran."""
    assert result.completed is completed
    assert result.ran_tests is ran_tests


def test_compare_needs_a_passing_baseline() -> None:
    """A HEAD break is a candidate only when the pinned side passed it."""
    pinned = _result(
        a="passed", b="failed", c="skipped", d="xfailed", f="failed", h="failed"
    )
    head = _result(
        a="failed", b="failed", c="failed", d="error", e="failed", h="passed"
    )

    comparison = compare(pinned, head)

    assert comparison.candidates == ["t.py::a"]
    assert comparison.inconclusive == ["t.py::c", "t.py::d", "t.py::e"]
    assert comparison.fixed == ["t.py::h"]


def test_compare_collection_error_against_a_collected_module() -> None:
    """A module that fails to import on HEAD regresses from one that passed."""
    pinned = RunResult(0, {"tests/m.py::test_a": "passed"})
    head = RunResult(1, {}, frozenset({"tests/m.py"}))

    assert compare(pinned, head).candidates == ["tests/m.py"]


def test_settle_sorts_the_rerun() -> None:
    """Rerun: new, not reproduced, or inconclusive without a pinned pass."""
    candidates = ["t.py::new", "t.py::flaky", "t.py::both", "t.py::skipped"]
    head_rerun = _result(new="failed", flaky="passed", both="failed", skipped="failed")
    pinned_rerun = _result(
        new="passed", flaky="passed", both="failed", skipped="skipped"
    )

    verdict = settle(pinned_rerun, head_rerun, candidates)

    assert verdict.new == ["t.py::new"]
    assert verdict.not_reproduced == ["t.py::flaky", "t.py::both"]
    assert verdict.inconclusive == ["t.py::skipped"]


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


def test_slice_integrations_keeps_only_component_directories() -> None:
    """Helper test files are left out; each component directory names one."""
    paths = [
        "tests/helpers/test_selector.py",
        "tests/test_config.py",
        "tests/components/knx",
        "tests/components/cast",
    ]

    # The extras the slice needs follow, each once.
    assert slice_integrations(paths) == [
        "knx",
        "cast",
        "homeassistant_hardware",
        "qwikswitch",
    ]


class _StubRunner:
    """Stands in for the pytest runs, answering from a table by label."""

    def __init__(self, results: dict[str, RunResult]) -> None:
        self.results = results

    def run(
        self, side: Side, targets: list[str], label: str, *, rerun: bool = False
    ) -> RunResult:
        """Return the prepared result for this run's label."""
        del side, targets, rerun
        return self.results[label]


def _main_with(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    results: dict[str, RunResult],
) -> tuple[int, str]:
    """Run main against a stand-in runner, with setup reduced to nothing."""
    core = tmp_path / "core"
    (core / "tests").mkdir(parents=True)
    monkeypatch.setattr(core_differential, "install_pinned", lambda *_: None)
    monkeypatch.setattr(core_differential, "check_import", lambda *_: None)
    monkeypatch.setattr(core_differential, "Runner", lambda **_: _StubRunner(results))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    status = core_differential.main(
        [
            str(core),
            "--pinned",
            "0.13.0",
            "--output",
            str(tmp_path / "out"),
            "--only",
            "tests",
        ]
    )
    return status, capsys.readouterr().err


def test_main_reports_a_confirmed_new_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Broken on HEAD twice, passing on the pinned side twice: exit 1."""
    status, _ = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {
            "pinned": _result(a="passed"),
            "head": _result(a="failed"),
            "head.rerun": _result(a="failed"),
            "pinned.rerun": _result(a="passed"),
        },
    )

    assert status == EXIT_NEW_FAILURES
    assert (tmp_path / "out" / "new-failures.txt").read_text() == "t.py::a\n"


def test_main_does_not_fail_on_a_skipped_baseline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A HEAD break whose pinned run skipped it is inconclusive: exit 0."""
    status, _ = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {
            "pinned": _result(a="skipped", b="passed"),
            "head": _result(a="failed", b="passed"),
        },
    )

    assert status == EXIT_CLEAN
    summary = (tmp_path / "out" / "summary.md").read_text()
    assert "## Inconclusive, no passing pinned baseline (not counted): 1" in summary


def test_main_incomplete_rerun_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rerun that does not complete makes the comparison mean nothing."""
    status, error = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {
            "pinned": _result(a="passed"),
            "head": _result(a="failed"),
            "head.rerun": _result(None, a="failed"),
            "pinned.rerun": _result(a="passed"),
        },
    )

    assert status == EXIT_INCOMPLETE
    assert "head.rerun did not complete" in error


def test_main_no_tests_ran_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only collection errors, the same on both sides, is not a clean run."""
    collection_only = RunResult(1, {}, frozenset({"tests/m.py"}))
    status, error = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {"pinned": collection_only, "head": collection_only},
    )

    assert status == EXIT_INCOMPLETE
    assert "no test ran" in error


def test_main_clears_an_earlier_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reports from an earlier run go; another tool's files in the directory stay."""
    output = tmp_path / "out"
    (output / "pinned-probatio").mkdir(parents=True)
    for stale in ("summary.md", "new-failures.txt", "head.log", "head.jsonl"):
        (output / stale).write_text("stale\n")
    for foreign in ("build.log", "events.jsonl", "other.failed"):
        (output / foreign).write_text("not ours\n")

    status, _ = _main_with(
        monkeypatch, tmp_path, capsys, {"pinned": _result(None), "head": _result(None)}
    )

    assert status == EXIT_INCOMPLETE
    assert sorted(path.name for path in output.iterdir()) == [
        "build.log",
        "events.jsonl",
        "other.failed",
        "pinned-probatio",
    ]


def test_main_setup_failure_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Core checkout without an exact pin stops with exit 2, on stderr."""
    core = tmp_path / "core"
    (core / "tests").mkdir(parents=True)
    (core / "pyproject.toml").write_text('[project]\ndependencies = ["probatio"]\n')

    status = core_differential.main(
        [str(core), "--output", str(tmp_path / "out"), "--only", "tests"]
    )

    assert status == EXIT_INCOMPLETE
    assert "No exact `probatio==` pin" in capsys.readouterr().err


def test_plugin_reports_every_outcome(pytester: pytest.Pytester) -> None:
    """The plugin writes exact node ids, outcomes, and the closing line."""
    pytester.makepyfile(
        test_sample="""
        import pytest

        def test_pass():
            pass

        def test_fail():
            assert False

        @pytest.mark.parametrize("value", ["a] - b"])
        def test_value(value):
            assert False

        @pytest.mark.skip
        def test_skip():
            pass

        @pytest.mark.xfail
        def test_xfail():
            assert False

        @pytest.mark.xfail
        def test_xpass():
            pass

        @pytest.fixture
        def broken():
            raise RuntimeError

        def test_error(broken):
            pass
        """,
        test_unimportable="import not_a_module_anywhere\n",
    )
    report = pytester.path / "report.jsonl"
    pytester.syspathinsert(Path(core_differential.__file__).parent)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(core_differential.REPORT_VARIABLE, str(report))
        pytester.runpytest_inprocess(
            "-p", core_differential.REPORT_PLUGIN, "--continue-on-collection-errors"
        )

    result = parse_report(report.read_text())

    assert result.exit_status == 1
    assert result.collection_errors == {"test_unimportable.py"}
    assert result.outcomes == {
        "test_sample.py::test_pass": "passed",
        "test_sample.py::test_fail": "failed",
        "test_sample.py::test_value[a] - b]": "failed",
        "test_sample.py::test_skip": "skipped",
        "test_sample.py::test_xfail": "xfailed",
        "test_sample.py::test_xpass": "xpassed",
        "test_sample.py::test_error": "error",
    }


@pytest.mark.parametrize(
    ("exit_code", "completed"),
    [(0, True), (3, False)],
    ids=["exits-as-reported", "dies-after-reporting"],
)
def test_runner_requires_the_process_to_end_as_it_reported(
    tmp_path: Path,
    exit_code: int,
    completed: bool,  # noqa: FBT001
) -> None:
    """A report that closes cleanly does not count when the process then dies."""
    fake_python = tmp_path / "python"
    fake_python.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' \'{"nodeid": "t.py::a", "phase": "call", '
        '"outcome": "passed"}\' '
        '\'{"session": true, "exitstatus": 0, "counts": {}}\' '
        '> "$PROBATIO_DIFFERENTIAL_REPORT"\n'
        f"exit {exit_code}\n"
    )
    fake_python.chmod(0o755)
    runner = Runner(
        python=fake_python,
        core=tmp_path,
        output=tmp_path,
        workers=0,
        test_timeout=60,
        run_timeout=60,
        rerun_timeout=60,
    )

    result = runner.run(Side("head", tmp_path), ["t.py"], "head")

    assert result.completed is completed
    assert result.passed("t.py::a")


def test_runner_ends_the_whole_process_group_on_a_timeout(tmp_path: Path) -> None:
    """A run that hits its limit leaves no worker process behind."""
    pid_file = tmp_path / "worker.pid"
    fake_python = tmp_path / "python"
    fake_python.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pid_file}\nwait\n")
    fake_python.chmod(0o755)
    runner = Runner(
        python=fake_python,
        core=tmp_path,
        output=tmp_path,
        workers=0,
        test_timeout=60,
        run_timeout=2,
        rerun_timeout=2,
    )

    result = runner.run(Side("head", tmp_path), ["t.py"], "head")

    assert not result.completed
    assert not _still_running(int(pid_file.read_text()))


def _still_running(pid: int, *, within: float = 5.0) -> bool:
    """Whether the process outlives a few seconds' grace (init reaps it then)."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    return True


def test_runner_runs_the_whole_slice_whatever_pytest_addopts_says(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An inherited ``-x`` cannot cut the slice short: ``--maxfail=0`` comes last."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    seen = tmp_path / "arguments"
    fake_python = tmp_path / "python"
    fake_python.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {seen}\n'
        'printf \'%s\\n\' \'{"session": true, "exitstatus": 0, "counts": {}}\' '
        '> "$PROBATIO_DIFFERENTIAL_REPORT"\n'
    )
    fake_python.chmod(0o755)
    runner = Runner(
        python=fake_python,
        core=tmp_path,
        output=tmp_path,
        workers=0,
        test_timeout=60,
        run_timeout=60,
        rerun_timeout=60,
    )

    runner.run(Side("head", tmp_path), ["t.py"], "head")

    assert "--maxfail=0" in seen.read_text().splitlines()
