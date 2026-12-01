"""Run a slice of Home Assistant Core's tests against two Probatio versions.

Home Assistant Core pins a released Probatio. This script runs a
validation-heavy slice of Core's own test suite twice, in the same Core
virtualenv: once against that pinned release and once against Probatio from
this repository's ``src``. Only a test that breaks against ``src`` while it
passes against the pinned release counts as a new failure. Tests that fail on
both sides are Core's business (a stale venv, a flaky test, a missing
package), not a Probatio regression, so they are reported but never fail the
run.

Neither side touches what the Core virtualenv has installed. Each one puts its
Probatio first on ``PYTHONPATH``: the pinned release is installed with
``uv pip install --target`` into a scratch directory under the output
directory, the other side is the ``src`` directory itself. Before the slice
runs, each side checks that ``import probatio`` really resolves there, so the
two runs can never quietly test the same code.

A test that fails only against ``src`` is run a second time, alone, on both
sides. It counts as new only when it fails again against ``src`` and passes
again against the pinned release; anything else is reported as not
reproduced. That keeps a flaky Core test from turning a nightly run red.

Exit status: 0 when there are no new failures, 1 when there are, 2 when a run
could not complete (a crash, an interrupted session, a timeout), so the
comparison means nothing.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

# The slice: Core's validation-heavy tests. The helpers that build and run
# schemas (config_validation, selectors, services, scripts, conditions,
# triggers, data entry flows), the config loader, and the integrations that
# lean hardest on schemas or export them (LLM tools, MCP, websocket commands).
# Core moves tests around; a path missing from the checkout is skipped with a
# note rather than failing the run.
TEST_SLICE = (
    "tests/helpers/test_config_validation.py",
    "tests/helpers/test_validation_errors.py",
    "tests/helpers/test_llm.py",
    "tests/helpers/test_selector.py",
    "tests/helpers/test_data_entry_flow.py",
    "tests/helpers/test_schema_config_entry_flow.py",
    "tests/helpers/test_service.py",
    "tests/helpers/test_script.py",
    "tests/helpers/test_script_collect_errors.py",
    "tests/helpers/test_condition.py",
    "tests/helpers/test_trigger.py",
    "tests/helpers/test_check_config.py",
    "tests/helpers/test_collection.py",
    "tests/test_config.py",
    "tests/test_data_entry_flow.py",
    "tests/components/websocket_api",
    "tests/components/config",
    "tests/components/automation",
    "tests/components/script",
    "tests/components/blueprint",
    "tests/components/knx",
    "tests/components/mcp",
    "tests/components/mcp_server",
    "tests/components/template",
    "tests/components/conversation",
    "tests/components/openai_conversation",
    "tests/components/ai_task",
    "tests/components/energy",
    "tests/components/zwave_js",
    "tests/components/mobile_app",
    "tests/components/frontend",
    "tests/components/lovelace",
)

PROBATIO_SRC = Path(__file__).resolve().parents[2] / "src"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "results"

# pytest's own exit codes: 0 all passed, 1 some tests failed. Anything else
# (interrupted, internal error, usage error, nothing collected) means the run
# did not finish, and its failure list cannot be compared.
PYTEST_COMPLETED = {0, 1}

# Above this many new failures the rerun is skipped: that is a real break, not
# a handful of flaky tests, and rerunning it would double the wall time.
RERUN_LIMIT = 100

# The short test summary that `-rfE` prints: one line per failed or errored
# test, its node id, then an optional " - " and the start of the message. The
# path and test name never hold a space, but a parameter id in brackets can,
# even a " - ", so the brackets are matched as a unit before the message.
_FAILURE_LINE = re.compile(
    r"^(?P<outcome>FAILED|ERROR) (?P<node>[^\s\[]+(?:\[.*?\])?)(?: - .*)?$"
)

# The closing line, like "15 failed, 12364 passed, 8 xfailed in 919.58s".
# Without -q pytest pads it with "=" on both sides.
_SUMMARY_LINE = re.compile(
    r"^=*\s*((\d+ [a-z]+(, )?)+|no tests ran) in \d+(\.\d+)?s\b.*?=*$"
)


def _say(message: str) -> None:
    """Print a progress line right away, so a CI log shows it as it happens."""
    print(message, flush=True)  # noqa: T201


@dataclass(frozen=True)
class Side:
    """One of the two Probatio versions under comparison."""

    name: str
    probatio_path: Path


@dataclass(frozen=True)
class RunResult:
    """What one pytest run left behind."""

    exit_code: int | None
    failures: dict[str, str]
    summary: str

    @property
    def completed(self) -> bool:
        """Whether the run finished, so its failure list can be compared.

        The summary line is required too: exit status 1 is also what Python
        returns when pytest never started (``No module named pytest``), and
        that output holds no failures, which would read as a clean run.
        """
        return self.exit_code in PYTEST_COMPLETED and bool(self.summary)


def parse_failures(output: str) -> dict[str, str]:
    """Map each failed or errored node id in pytest output to its outcome.

    A test that both fails and errors (in teardown, for example) is listed
    once, as ``FAILED, ERROR``. What counts is that it broke, not how.
    """
    failures: dict[str, str] = {}
    for line in output.splitlines():
        match = _FAILURE_LINE.match(line)
        if match is None:
            continue

        node, outcome = match["node"], match["outcome"]
        if node in failures and outcome not in failures[node]:
            failures[node] = f"{failures[node]}, {outcome}"
        else:
            failures.setdefault(node, outcome)

    return failures


def parse_summary(output: str) -> str:
    """Return pytest's closing summary line, or an empty string without one."""
    for line in reversed(output.splitlines()):
        if _SUMMARY_LINE.match(line.strip()):
            return line.strip(" =")

    return ""


def resolve_pinned_version(core: Path) -> str:
    """Find the Probatio version Home Assistant Core pins.

    ``package_constraints.txt`` is what Core's installs honor, so it wins.
    The ``pyproject.toml`` dependency list is the fallback for a checkout
    where the constraint is missing.
    """
    constraints = core / "homeassistant" / "package_constraints.txt"
    if constraints.is_file():
        for line in constraints.read_text().splitlines():
            if match := re.fullmatch(r"probatio==(\S+)", line.strip()):
                return match[1]

    pyproject = core / "pyproject.toml"
    if pyproject.is_file():
        dependencies = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
        for dependency in dependencies:
            if match := re.fullmatch(r"probatio==(\S+)", dependency.strip()):
                return match[1]

    message = f"No `probatio==` pin found in {core}."
    raise SystemExit(message)


def existing_slice(core: Path) -> list[str]:
    """Return the slice paths that exist in this Core checkout."""
    return [path for path in TEST_SLICE if (core / path).exists()]


def slice_integrations(paths: list[str]) -> list[str]:
    """Return the integrations whose tests are in the slice.

    Their requirements are what a fresh Core virtualenv needs on top of Core's
    own and its test requirements, which is how the nightly workflow keeps the
    install small.
    """
    prefix = "tests/components/"
    return [path.removeprefix(prefix) for path in paths if path.startswith(prefix)]


def install_pinned(python: Path, version: str, target: Path) -> None:
    """Install the pinned Probatio release into its own directory.

    Probatio has no runtime dependencies, so ``--no-deps`` keeps the target to
    just the one package, and the Core venv stays as it is.
    """
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "uv",
            "pip",
            "install",
            "--quiet",
            "--python",
            str(python),
            "--target",
            str(target),
            "--no-deps",
            f"probatio=={version}",
        ],
        check=True,
    )


def side_environment(side: Side) -> dict[str, str]:
    """Return the environment that puts this side's Probatio first."""
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(side.probatio_path)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def check_import(python: Path, core: Path, side: Side) -> None:
    """Fail unless ``import probatio`` resolves to this side's copy.

    Without this check, a typo in a path would run both sides against the
    Probatio installed in the Core venv, and the comparison would always come
    out clean.
    """
    completed = subprocess.run(  # noqa: S603
        [str(python), "-c", "import probatio; print(probatio.__file__)"],
        cwd=core,
        env=side_environment(side),
        check=True,
        capture_output=True,
        text=True,
    )
    location = Path(completed.stdout.strip()).resolve()
    if not location.is_relative_to(side.probatio_path.resolve()):
        message = (
            f"The {side.name} side imports probatio from {location}, "
            f"not from {side.probatio_path}."
        )
        raise SystemExit(message)

    _say(f"The {side.name} side imports probatio from {location}.")


@dataclass(frozen=True)
class Runner:
    """Runs pytest inside the Core checkout, with one side's Probatio."""

    python: Path
    core: Path
    output: Path
    workers: int
    test_timeout: int
    run_timeout: int

    def run(
        self, side: Side, targets: list[str], label: str, *, workers: int | None = None
    ) -> RunResult:
        """Run pytest over the targets and parse what it printed.

        Core's own pytest configuration applies (its ``addopts`` included),
        the same way it does in Core's CI. ``--continue-on-collection-errors``
        keeps a module that fails to import from aborting the whole session:
        it shows up as an ``ERROR`` entry instead, and is compared like any
        other. The full output lands in ``<label>.log``.
        """
        command = [
            str(self.python),
            "-m",
            "pytest",
            *targets,
            "-p",
            "no:cacheprovider",
            "-q",
            "--no-header",
            "-rfE",
            "--continue-on-collection-errors",
            f"--timeout={self.test_timeout}",
            f"--numprocesses={self.workers if workers is None else workers}",
        ]
        log = self.output / f"{label}.log"
        _say(f"Running {len(targets)} target(s) against the {side.name} side.")

        try:
            completed = subprocess.run(  # noqa: S603
                command,
                cwd=self.core,
                env=side_environment(side),
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=self.run_timeout,
            )
        except subprocess.TimeoutExpired as error:
            # The partial output can come back as bytes, even in text mode.
            partial = error.stdout or b""
            if isinstance(partial, bytes):
                partial = partial.decode(errors="replace")
            log.write_text(partial)
            return RunResult(exit_code=None, failures={}, summary="timed out")

        log.write_text(completed.stdout)
        return RunResult(
            exit_code=completed.returncode,
            failures=parse_failures(completed.stdout),
            summary=parse_summary(completed.stdout),
        )


def confirm(
    runner: Runner, pinned: Side, head: Side, candidates: list[str]
) -> tuple[list[str], list[str]]:
    """Rerun the candidate new failures alone, and split confirmed from not.

    Each side reruns just the candidates, in one process. A candidate is
    confirmed when it fails again on HEAD and passes again on the pinned
    release. Anything else, like a flaky or order-dependent Core test, is not
    counted. Past ``RERUN_LIMIT`` candidates, or when a rerun does not
    complete, every candidate counts: a break that large is not flakiness.
    """
    if not candidates or len(candidates) > RERUN_LIMIT:
        return candidates, []

    head_rerun = runner.run(head, candidates, "head.rerun", workers=0)
    pinned_rerun = runner.run(pinned, candidates, "pinned.rerun", workers=0)
    if not (head_rerun.completed and pinned_rerun.completed):
        _say("A rerun did not complete; counting every candidate as new.")
        return candidates, []

    confirmed = [
        node
        for node in candidates
        if node in head_rerun.failures and node not in pinned_rerun.failures
    ]
    unconfirmed = [node for node in candidates if node not in confirmed]
    return confirmed, unconfirmed


def write_failures(path: Path, failures: dict[str, str]) -> None:
    """Write a failure list, one ``OUTCOME node`` line each, sorted by node."""
    lines = [f"{failures[node]} {node}" for node in sorted(failures)]
    path.write_text("".join(f"{line}\n" for line in lines))


def format_report(  # noqa: PLR0913
    *,
    pinned_version: str,
    results: dict[str, RunResult],
    new: list[str],
    unconfirmed: list[str],
    fixed: list[str],
    skipped: list[str],
) -> str:
    """Render the outcome as Markdown, for the console and the job summary."""
    lines = [
        "# Home Assistant Core differential",
        "",
        f"Pinned Probatio: `{pinned_version}`, compared with `src` at HEAD.",
        "",
        "| Side | Summary | Failed or errored |",
        "| ---- | ------- | ----------------: |",
    ]
    lines.extend(
        f"| {name} | {result.summary or 'no summary'} | {len(result.failures)} |"
        for name, result in results.items()
    )

    sections = (
        ("New failures (break on HEAD, pass on the pinned release)", new),
        ("Not reproduced on rerun (likely flaky, not counted)", unconfirmed),
        ("Fixed on HEAD (fail on the pinned release, pass on HEAD)", fixed),
        ("Slice paths missing from this Core checkout", skipped),
    )
    for title, entries in sections:
        lines.extend(["", f"## {title}: {len(entries)}"])
        if entries:
            lines.append("")
            lines.extend(f"- `{entry}`" for entry in entries)

    return "\n".join(lines) + "\n"


def parse_arguments(arguments: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "core",
        type=Path,
        help="the Home Assistant Core checkout, with its virtualenv set up",
    )
    parser.add_argument(
        "--python",
        type=Path,
        help="the Core virtualenv's interpreter (default: CORE/.venv/bin/python)",
    )
    parser.add_argument(
        "--probatio-src",
        type=Path,
        default=PROBATIO_SRC,
        help="the Probatio source directory to test (default: this repository's src)",
    )
    parser.add_argument(
        "--pinned",
        help="the Probatio release to compare with (default: Core's own pin)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="where the logs and failure lists go (default: %(default)s)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=3,
        help="pytest-xdist workers per run (default: %(default)s)",
    )
    parser.add_argument(
        "--test-timeout",
        type=int,
        default=120,
        help="seconds a single test may take (default: %(default)s)",
    )
    parser.add_argument(
        "--run-timeout",
        type=int,
        default=3600,
        help="seconds a whole run may take (default: %(default)s)",
    )
    parser.add_argument(
        "--list-integrations",
        action="store_true",
        help="print the integrations the slice covers in this checkout, then exit",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        metavar="PATH",
        help="run these test paths instead of the whole slice",
    )
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    """Run the slice on both sides, compare, and report."""
    options = parse_arguments(arguments)
    core = options.core.resolve()
    if options.list_integrations:
        _say(" ".join(slice_integrations(existing_slice(core))))
        return 0

    python = (options.python or core / ".venv" / "bin" / "python").absolute()
    output = options.output.resolve()
    output.mkdir(parents=True, exist_ok=True)

    pinned_version = options.pinned or resolve_pinned_version(core)
    pinned_target = output / "pinned-probatio"
    install_pinned(python, pinned_version, pinned_target)

    sides = (
        Side(f"pinned ({pinned_version})", pinned_target),
        Side("HEAD", options.probatio_src.resolve()),
    )
    pinned, head = sides
    for side in sides:
        check_import(python, core, side)

    if options.only:
        targets, skipped = options.only, []
    else:
        targets = existing_slice(core)
        skipped = [path for path in TEST_SLICE if path not in targets]
        for path in skipped:
            _say(f"Skipping {path}: not in this Core checkout.")

    if not targets:
        _say("None of the slice exists in this Core checkout.")
        return 2

    runner = Runner(
        python=python,
        core=core,
        output=output,
        workers=options.workers,
        test_timeout=options.test_timeout,
        run_timeout=options.run_timeout,
    )
    results: dict[str, RunResult] = {}
    for side, label in ((pinned, "pinned"), (head, "head")):
        result = runner.run(side, targets, label)
        results[side.name] = result
        write_failures(output / f"{label}.failed", result.failures)
        _say(f"{side.name}: {result.summary or 'no summary'}")

        if not result.completed:
            _say(
                f"The {side.name} run did not complete (exit {result.exit_code}); "
                f"see {output / f'{label}.log'}."
            )
            return 2

    pinned_failures = results[pinned.name].failures
    head_failures = results[head.name].failures
    candidates = sorted(set(head_failures) - set(pinned_failures))
    fixed = sorted(set(pinned_failures) - set(head_failures))
    new, unconfirmed = confirm(runner, pinned, head, candidates)

    (output / "new-failures.txt").write_text("".join(f"{node}\n" for node in new))
    report = format_report(
        pinned_version=pinned_version,
        results=results,
        new=new,
        unconfirmed=unconfirmed,
        fixed=fixed,
        skipped=skipped,
    )
    (output / "summary.md").write_text(report)
    _say(report)

    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(step_summary).open("a") as summary_file:
            summary_file.write(report)

    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
