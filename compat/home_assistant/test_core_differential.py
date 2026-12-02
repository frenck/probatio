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
    KNOWN_DIFFERENCES,
    Runner,
    RunResult,
    SetupError,
    Side,
    compare,
    hold_against_known,
    load_known_differences,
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


def test_load_known_differences_skips_comments_and_blank_lines(
    tmp_path: Path,
) -> None:
    """Comments and blank lines are skipped; each entry keeps its exact node id."""
    path = tmp_path / "known.txt"
    path.write_text(
        "# A header.\n"
        "\n"
        "   # An indented comment.\n"
        "t.py::a  # changed on purpose, # and the reason may hold a hash\n"
        f"{_BRACKET_NODE}\t#\tthe tab works too\n"
    )

    assert load_known_differences(path) == {
        "t.py::a": "changed on purpose, # and the reason may hold a hash",
        _BRACKET_NODE: "the tab works too",
    }


@pytest.mark.parametrize(
    "entry",
    ["t.py::a", "t.py::a  #", "t.py::a  #   ", "t.py::a# glued to the node"],
    ids=["no-hash", "empty-reason", "blank-reason", "no-space-before-hash"],
)
def test_load_known_differences_requires_a_reason(tmp_path: Path, entry: str) -> None:
    """An entry without a reason after whitespace and ``#`` is a setup error."""
    path = tmp_path / "known.txt"
    path.write_text(f"# Header.\n{entry}\n")

    with pytest.raises(SetupError, match=r"known\.txt:2: expected"):
        load_known_differences(path)


def test_load_known_differences_rejects_a_duplicate(tmp_path: Path) -> None:
    """A node listed twice is a setup error naming the second line."""
    path = tmp_path / "known.txt"
    path.write_text("t.py::a  # one reason\nt.py::a  # another reason\n")

    with pytest.raises(SetupError, match=r"known\.txt:2: `t\.py::a` is listed twice"):
        load_known_differences(path)


def test_load_known_differences_missing_file(tmp_path: Path) -> None:
    """A path that does not exist is a setup error, not an empty list."""
    with pytest.raises(SetupError, match="Cannot read the known differences"):
        load_known_differences(tmp_path / "missing.txt")


def test_load_known_differences_undecodable_file(tmp_path: Path) -> None:
    """A list that is not valid UTF-8 is a setup error, not a crash."""
    path = tmp_path / "known.txt"
    path.write_bytes(b"t.py::a  # \xff\xfe\n")

    with pytest.raises(SetupError, match="Cannot read the known differences"):
        load_known_differences(path)


def test_shipped_known_differences_load() -> None:
    """The checked-in list parses, so a typo in it fails here, not after an hour."""
    known = load_known_differences(KNOWN_DIFFERENCES)

    assert all(node.startswith("tests/") for node in known)


def test_hold_against_known_splits_and_finds_stale() -> None:
    """Listed new failures are known, the rest unlisted, listed passes stale."""
    known = {"t.py::a": "reason a", "t.py::c": "reason c", "t.py::gone": "reason"}
    head = _result(a="failed", b="failed", c="passed")

    listing = hold_against_known(["t.py::a", "t.py::b"], known, head, whole_slice=True)

    assert listing.known == ["t.py::a"]
    assert listing.unlisted == ["t.py::b"]
    assert listing.stale == ["t.py::c", "t.py::gone"]


def test_hold_against_known_leaves_entries_without_evidence() -> None:
    """Still broken on HEAD without being new, or skipped: not stale."""
    known = {"t.py::broken": "reason", "t.py::skipped": "reason"}
    head = _result(broken="failed", skipped="skipped")

    listing = hold_against_known([], known, head, whole_slice=True)

    assert listing.stale == []


def test_hold_against_known_entries_under_a_collector_that_did_not_run() -> None:
    """A listed test whose module failed to collect, or was skipped, is not gone."""
    known = {"bad.py::a": "reason", "skip.py::b": "reason", "t.py::gone": "reason"}
    head = RunResult(
        1,
        {"t.py::other": "passed"},
        frozenset({"bad.py"}),
        frozenset({"skip.py"}),
    )

    listing = hold_against_known([], known, head, whole_slice=True)

    assert listing.stale == ["t.py::gone"]


def test_hold_against_known_part_of_the_slice() -> None:
    """With ``--only``, only entries that pass on HEAD can be stale."""
    known = {
        "t.py::c": "reason c",
        "t.py::gone": "reason",
        "t.py::skipped": "reason",
        "m.py": "module",
    }
    head = RunResult(
        1, {"t.py::c": "passed", "t.py::skipped": "skipped", "m.py::test_x": "passed"}
    )

    listing = hold_against_known([], known, head, whole_slice=False)

    assert listing.stale == ["m.py", "t.py::c"]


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


def _main_with(  # noqa: PLR0913
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    results: dict[str, RunResult],
    known: str = "",
    *,
    github_actions: bool = False,
) -> tuple[int, pytest.CaptureResult[str]]:
    """Run main against a stand-in runner, with setup reduced to nothing."""
    core = tmp_path / "core"
    (core / "tests").mkdir(parents=True)
    known_differences = tmp_path / "known_differences.txt"
    known_differences.write_text(known)
    monkeypatch.setattr(core_differential, "install_pinned", lambda *_: None)
    monkeypatch.setattr(core_differential, "check_import", lambda *_: None)
    monkeypatch.setattr(core_differential, "Runner", lambda **_: _StubRunner(results))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    if github_actions:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    status = core_differential.main(
        [
            str(core),
            "--pinned",
            "0.13.0",
            "--output",
            str(tmp_path / "out"),
            "--known-differences",
            str(known_differences),
            "--only",
            "tests",
        ]
    )
    return status, capsys.readouterr()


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
    status, captured = _main_with(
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
    assert "head.rerun did not complete" in captured.err


def test_main_no_tests_ran_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only collection errors, the same on both sides, is not a clean run."""
    collection_only = RunResult(1, {}, frozenset({"tests/m.py"}))
    status, captured = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {"pinned": collection_only, "head": collection_only},
    )

    assert status == EXIT_INCOMPLETE
    assert "no test ran" in captured.err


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


_KNOWN_A = "t.py::a  # intended, Core's snapshot pins the old output\n"

# Rerun results for a run where t.py::a and t.py::b are both new failures.
_A_AND_B_BREAK = {
    "pinned": _result(a="passed", b="passed"),
    "head": _result(a="failed", b="failed"),
    "head.rerun": _result(a="failed", b="failed"),
    "pinned.rerun": _result(a="passed", b="passed"),
}


def test_main_known_differences_only_exits_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A new failure that is listed is reported apart and does not fail the run."""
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
        known=_KNOWN_A,
    )

    assert status == EXIT_CLEAN
    assert (tmp_path / "out" / "new-failures.txt").read_text() == ""
    summary = (tmp_path / "out" / "summary.md").read_text()
    assert "## New failures (break on HEAD, pass on the pinned release): 0" in summary
    assert "## Known differences (listed, not counted): 1" in summary
    assert "- `t.py::a`: intended, Core's snapshot pins the old output" in summary


def test_main_known_and_unlisted_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A listed failure does not excuse an unlisted one beside it."""
    status, _ = _main_with(
        monkeypatch, tmp_path, capsys, _A_AND_B_BREAK, known=_KNOWN_A
    )

    assert status == EXIT_NEW_FAILURES
    assert (tmp_path / "out" / "new-failures.txt").read_text() == "t.py::b\n"
    summary = (tmp_path / "out" / "summary.md").read_text()
    assert "## New failures (break on HEAD, pass on the pinned release): 1" in summary
    assert "## Known differences (listed, not counted): 1" in summary


def test_main_reports_stale_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A listed test that passes on HEAD is stale: reported, not failing."""
    status, _ = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {"pinned": _result(a="passed"), "head": _result(a="passed")},
        known=_KNOWN_A,
    )

    assert status == EXIT_CLEAN
    output = tmp_path / "out"
    assert (output / "stale-known-differences.txt").read_text() == "t.py::a\n"
    summary = (output / "summary.md").read_text()
    assert "## Stale known differences (listed, passing on HEAD or gone): 1" in summary
    assert "- `t.py::a`: intended, Core's snapshot pins the old output" in summary


def test_main_ignores_entries_the_run_did_not_reach(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under ``--only``, an entry for a test HEAD never ran is not stale."""
    status, _ = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {"pinned": _result(b="passed"), "head": _result(b="passed")},
        known=_KNOWN_A,
    )

    assert status == EXIT_CLEAN
    assert (tmp_path / "out" / "stale-known-differences.txt").read_text() == ""


@pytest.mark.parametrize("github_actions", [True, False])
def test_main_warns_about_stale_entries_under_github_actions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    github_actions: bool,  # noqa: FBT001
) -> None:
    """A stale entry is a workflow warning under GitHub Actions, only there."""
    status, captured = _main_with(
        monkeypatch,
        tmp_path,
        capsys,
        {"pinned": _result(a="passed"), "head": _result(a="passed")},
        known=_KNOWN_A,
        github_actions=github_actions,
    )

    assert status == EXIT_CLEAN
    warning = (
        "::warning::Stale known difference, passing on HEAD or gone: t.py::a "
        "(intended, Core's snapshot pins the old output)"
    )
    assert (warning in captured.out) is github_actions


def test_main_rejects_a_broken_known_differences_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry without a reason stops the run with exit 2 before anything runs."""
    status, captured = _main_with(monkeypatch, tmp_path, capsys, {}, known="t.py::a\n")

    assert status == EXIT_INCOMPLETE
    assert "expected `<node id>  # <reason>`" in captured.err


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
        test_skipped_whole="import pytest\npytest.skip(allow_module_level=True)\n",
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
    assert result.collection_skips == {"test_skipped_whole.py"}
    assert "1 skipped at collection" in result.summary()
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
