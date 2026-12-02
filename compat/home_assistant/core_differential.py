"""Run a slice of Home Assistant Core's tests against two Probatio versions.

Home Assistant Core pins a released Probatio. This script runs a
validation-heavy slice of Core's own test suite twice, in the same Core
virtualenv: once against that pinned release and once against Probatio from
this repository's ``src``. A test counts as a new failure only when it breaks
against ``src`` and actually passed against the pinned release. Tests that
break on both sides are Core's business (a stale venv, a flaky test, a missing
package), not a Probatio regression, so they are reported but never fail the
run.

Neither side touches what the Core virtualenv has installed. Each one puts its
Probatio first on ``PYTHONPATH``: the pinned release is installed with
``uv pip install --target`` into a directory under the output directory, the
other side is the ``src`` directory itself. Before the slice runs, each side
checks that ``import probatio`` really resolves there, so the two runs can
never quietly test the same code.

The outcomes come from ``differential_report.py``, a small pytest plugin next
to this file, which writes every test's exact node id and outcome as JSON
lines. Nothing here reads pytest's terminal output.

A candidate new failure is run a second time, alone, on both sides. It counts
as new only when it breaks again against ``src`` and passes again against the
pinned release. One that does not break again is reported as not reproduced.
One without a passing baseline on the pinned side (skipped, xfailed, missing)
is reported as inconclusive. Neither of those fails the run. Past
``RERUN_LIMIT`` candidates the rerun is skipped and every candidate counts.

A new failure that ``known_differences.txt`` lists is a known difference:
Probatio changed on purpose, and Core's tests still pin the old behavior. It is
reported in its own section and does not fail the run. A listed node that
passes on HEAD, or is gone from the slice, is stale, and is reported so the
list cannot rot.

Exit status: 0 when there are no new failures outside the known differences,
1 when there are, 2 when the comparison means nothing: setup failed (the known
differences included), or a run (or a rerun) did not complete, or no test
actually ran.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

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

HERE = Path(__file__).resolve().parent
PROBATIO_SRC = HERE.parents[1] / "src"
DEFAULT_OUTPUT = HERE / "results"
KNOWN_DIFFERENCES = HERE / "known_differences.txt"

# One known difference: a node id, then a ``#`` after whitespace, then the
# reason. The node id ends at the first `` #``, so the reason may hold any
# character, and the reason cannot be left out.
_KNOWN_ENTRY = re.compile(r"(?P<node>\S.*?)\s+#\s*(?P<reason>\S.*)")

# The plugin that writes the outcomes, and the variable naming its file. The
# plugin module sits next to this script and is imported from there.
REPORT_PLUGIN = "differential_report"
REPORT_VARIABLE = "PROBATIO_DIFFERENTIAL_REPORT"

# pytest's own exit statuses: 0 all passed, 1 some tests failed. Anything else
# (interrupted, internal error, usage error, nothing collected) means the run
# did not finish, and its outcomes cannot be compared.
PYTEST_COMPLETED = {0, 1}

# Above this many candidates the rerun is skipped and every candidate counts as
# new: a break that size is not a handful of flaky tests, and rerunning it
# alone, one process per side, would take longer than the slice itself.
RERUN_LIMIT = 100

# The exit statuses of this script.
EXIT_CLEAN = 0
EXIT_NEW_FAILURES = 1
EXIT_INCOMPLETE = 2

BROKEN = frozenset({"failed", "error"})

# When phases of one test disagree, the worst outcome is the test's outcome.
_OUTCOME_RANK = ("failed", "error", "xpassed", "passed", "xfailed", "skipped")

# The pytest runs a comparison makes, each writing ``<label>.log`` and
# ``<label>.jsonl``.
_RUN_LABELS = ("pinned", "head", "pinned.rerun", "head.rerun")

# Every file a comparison writes in the output directory, by exact name; cleared
# before each invocation so nothing from an earlier run sits beside the new
# results. Exact names, not patterns: ``--output`` may point at a directory
# other tools write to as well, and their files are not ours to remove. The
# pinned install is not on this list either: it is reused.
_RUN_FILES = (
    *(f"{label}.{suffix}" for label in _RUN_LABELS for suffix in ("log", "jsonl")),
    "pinned.failed",
    "head.failed",
    "summary.md",
    "new-failures.txt",
    "stale-known-differences.txt",
)


class SetupError(Exception):
    """Setup failed before any comparison could start."""


class IncompleteRunError(Exception):
    """A run or a rerun did not complete, so its outcomes cannot be trusted."""


def _say(message: str) -> None:
    """Print a progress line right away, so a CI log shows it as it happens."""
    print(message, flush=True)  # noqa: T201


@dataclass(frozen=True)
class Side:
    """One of the two Probatio versions under comparison."""

    name: str
    probatio_path: Path


def _is_within(node: str, collector: str) -> bool:
    """Whether the node is the collector itself or sits under it."""
    return node == collector or node.startswith((f"{collector}::", f"{collector}/"))


@dataclass(frozen=True)
class RunResult:
    """The outcomes one pytest run reported.

    ``exit_status`` is ``None`` when the closing line never arrived: the run
    was killed, timed out, or pytest never started.
    """

    exit_status: int | None
    outcomes: dict[str, str] = field(default_factory=dict)
    collection_errors: frozenset[str] = frozenset()
    collection_skips: frozenset[str] = frozenset()

    @property
    def completed(self) -> bool:
        """Whether pytest finished the session with a comparable status."""
        return self.exit_status in PYTEST_COMPLETED

    @property
    def ran_tests(self) -> bool:
        """Whether at least one test got past collection and was not skipped."""
        return any(outcome != "skipped" for outcome in self.outcomes.values())

    def broken(self, node: str) -> bool:
        """Whether the node failed, errored, or (as a module) failed to collect."""
        return node in self.collection_errors or self.outcomes.get(node) in BROKEN

    def broken_nodes(self) -> dict[str, str]:
        """Every broken node with its outcome, collection errors included."""
        nodes = {
            node: outcome
            for node, outcome in self.outcomes.items()
            if outcome in BROKEN
        }
        nodes.update(dict.fromkeys(self.collection_errors, "collection error"))
        return nodes

    def passed(self, node: str) -> bool:
        """Whether the node is a passing baseline in this run.

        A test passes when its outcome is ``passed``. A module that failed to
        collect on the other side passes here when it collected, at least one
        test under it passed, and none of them broke.
        """
        if node in self.collection_errors:
            return False
        if node in self.outcomes:
            return self.outcomes[node] == "passed"

        children = self._child_outcomes(node)
        return "passed" in children and not BROKEN.intersection(children)

    def reported(self, node: str) -> bool:
        """Whether this run said anything about the node.

        It did when it has an outcome for the node or a test under it, or when
        the node or a collector above it failed to collect or was skipped
        whole: the tests under such a collector never ran, but they are not
        gone either.
        """
        collectors = self.collection_errors | self.collection_skips
        return (
            node in self.outcomes
            or bool(self._child_outcomes(node))
            or any(_is_within(node, collector) for collector in collectors)
        )

    def _child_outcomes(self, node: str) -> list[str]:
        """The outcomes of the tests under a module or directory node."""
        return [
            outcome
            for child, outcome in self.outcomes.items()
            if child.startswith((f"{node}::", f"{node}/"))
        ]

    def summary(self) -> str:
        """Count the outcomes per test, like pytest's own closing line."""
        if self.exit_status is None:
            return "did not complete"

        counts = Counter(self.outcomes.values())
        if self.collection_errors:
            counts["failed to collect"] = len(self.collection_errors)
        if self.collection_skips:
            counts["skipped at collection"] = len(self.collection_skips)
        parts = [f"{count} {outcome}" for outcome, count in sorted(counts.items())]
        return f"{', '.join(parts) or 'no tests ran'} (exit {self.exit_status})"


@dataclass(frozen=True)
class Comparison:
    """How the HEAD run's broken nodes relate to the pinned run."""

    candidates: list[str]
    inconclusive: list[str]
    fixed: list[str]


@dataclass(frozen=True)
class Verdict:
    """The candidates, settled after the rerun."""

    new: list[str]
    not_reproduced: list[str] = field(default_factory=list)
    inconclusive: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Listing:
    """The confirmed new failures, held against the known differences."""

    unlisted: list[str]
    known: list[str]
    stale: list[str]


def parse_report(text: str) -> RunResult:
    """Read the plugin's JSON lines into one outcome per node.

    A test reports up to three phases; the worst outcome wins, so a test whose
    call passed but whose teardown errored is an ``error``. A line cut short by
    a killed run is skipped, and without the closing line the run counts as
    not completed.
    """
    outcomes: dict[str, str] = {}
    collection_errors: set[str] = set()
    collection_skips: set[str] = set()
    exit_status: int | None = None

    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue

        if entry.get("session"):
            exit_status = entry["exitstatus"]
            continue

        node, outcome = entry["nodeid"], entry["outcome"]
        if entry["phase"] == "collect":
            if outcome == "skipped":
                collection_skips.add(node)
            else:
                collection_errors.add(node)
            continue

        known = outcomes.get(node)
        if known is None or _OUTCOME_RANK.index(outcome) < _OUTCOME_RANK.index(known):
            outcomes[node] = outcome

    return RunResult(
        exit_status,
        outcomes,
        frozenset(collection_errors),
        frozenset(collection_skips),
    )


def compare(pinned: RunResult, head: RunResult) -> Comparison:
    """Sort what broke on HEAD by what the pinned run did with the same node.

    Broken on both sides: Core's business, left out. Passed on the pinned side:
    a candidate. Anything else on the pinned side (skipped, xfailed, xpassed,
    missing): inconclusive, since there is no passing baseline to regress from.
    Fixed is the other direction: broken on the pinned side, passed on HEAD.
    """
    candidates, inconclusive = [], []
    for node in sorted(head.broken_nodes()):
        if pinned.broken(node):
            continue
        if pinned.passed(node):
            candidates.append(node)
        else:
            inconclusive.append(node)

    fixed = sorted(node for node in pinned.broken_nodes() if head.passed(node))
    return Comparison(candidates, inconclusive, fixed)


def settle(
    pinned_rerun: RunResult, head_rerun: RunResult, candidates: list[str]
) -> Verdict:
    """Decide each candidate from the rerun of the candidates alone.

    New: broken again on HEAD and passing again on the pinned release. Not
    reproduced: HEAD did not break again, or the pinned side broke too.
    Inconclusive: HEAD broke again, but the pinned side has no passing result.
    """
    verdict = Verdict(new=[])
    for node in candidates:
        if head_rerun.broken(node) and pinned_rerun.passed(node):
            verdict.new.append(node)
        elif not head_rerun.broken(node) or pinned_rerun.broken(node):
            verdict.not_reproduced.append(node)
        else:
            verdict.inconclusive.append(node)

    return verdict


def load_known_differences(path: Path) -> dict[str, str]:
    """Read the known differences, each node id with the reason it is listed.

    One entry per line, ``<node id>  # <reason>``; blank lines and lines that
    start with ``#`` are comments. An entry without a reason, or a node listed
    twice, is a mistake in the list, and it stops the run before anything
    runs: a list that only half loads would quietly turn real failures green.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        message = f"Cannot read the known differences: {error}"
        raise SetupError(message) from error

    known: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue

        match = _KNOWN_ENTRY.fullmatch(entry)
        if match is None:
            message = f"{path}:{number}: expected `<node id>  # <reason>`."
            raise SetupError(message)

        node = match["node"]
        if node in known:
            message = f"{path}:{number}: `{node}` is listed twice."
            raise SetupError(message)

        known[node] = match["reason"]

    return known


def hold_against_known(
    new: list[str], known: Mapping[str, str], head: RunResult, *, whole_slice: bool
) -> Listing:
    """Split the new failures into known and unlisted, and find stale entries.

    A listed node is stale when the difference it names is gone: it passes on
    HEAD (Core bumped its pin and updated the test), or the whole slice ran
    without it (Core renamed or dropped the test). Anything else says nothing
    either way: a test that still breaks on HEAD without being a confirmed new
    failure (inconclusive, not reproduced, broken on both sides), one that was
    skipped, or, on a run over part of the slice (``--only``), one that was
    not run at all.
    """
    stale = [
        node
        for node in sorted(known)
        if node not in new
        and (head.passed(node) or (whole_slice and not head.reported(node)))
    ]
    return Listing(
        unlisted=[node for node in new if node not in known],
        known=[node for node in new if node in known],
        stale=stale,
    )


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
        project = tomllib.loads(pyproject.read_text()).get("project", {})
        for dependency in project.get("dependencies", []):
            if match := re.fullmatch(r"probatio==(\S+)", dependency.strip()):
                return match[1]

    message = f"No exact `probatio==` pin found in {core}."
    raise SetupError(message)


def existing_slice(core: Path) -> list[str]:
    """Return the slice paths that exist in this Core checkout."""
    return [path for path in TEST_SLICE if (core / path).exists()]


# Integrations the slice imports without testing them directly, so their
# requirements are not reached from the slice's own component directories:
# ``zwave_js``'s config flow tests import ``homeassistant_hardware`` (not in its
# manifest), ``lovelace``'s cast tests need PyChromecast from ``cast``, and
# ``tests/test_config.py`` imports ``pyqwikswitch``. Missing, every test that
# needs one errors on both sides and drops out of the comparison unseen.
EXTRA_INTEGRATIONS = ("homeassistant_hardware", "cast", "qwikswitch")


def slice_integrations(paths: list[str]) -> list[str]:
    """Return the integrations whose requirements the slice needs.

    Those whose tests are in the slice, plus ``EXTRA_INTEGRATIONS``. Their
    requirements are what a fresh Core virtualenv needs on top of Core's own and
    its test requirements, which is how the nightly workflow keeps the install
    small.
    """
    prefix = "tests/components/"
    tested = [path.removeprefix(prefix) for path in paths if path.startswith(prefix)]
    return [*tested, *(name for name in EXTRA_INTEGRATIONS if name not in tested)]


def install_pinned(python: Path, version: str, target: Path) -> None:
    """Install the pinned Probatio release into its own directory.

    Each version gets its own directory, so an install from an earlier run is
    reused as is. Probatio has no runtime dependencies, so ``--no-deps`` keeps
    the target to just the one package, and the Core venv stays as it is.
    """
    if any(target.glob(f"probatio-{version}.dist-info")):
        return

    try:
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
    except (OSError, subprocess.CalledProcessError) as error:
        message = f"Installing probatio=={version} into {target} failed: {error}"
        raise SetupError(message) from error


def side_environment(side: Side, report: Path | None = None) -> dict[str, str]:
    """Return the environment that puts this side's Probatio first.

    The plugin directory follows it on the path, so ``-p differential_report``
    imports without installing anything.
    """
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join((str(side.probatio_path), str(HERE)))
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if report is not None:
        environment[REPORT_VARIABLE] = str(report)
    return environment


def check_import(python: Path, core: Path, side: Side) -> None:
    """Fail unless ``import probatio`` resolves to this side's copy.

    Without this check, a typo in a path would run both sides against the
    Probatio installed in the Core venv, and the comparison would always come
    out clean.
    """
    try:
        completed = subprocess.run(  # noqa: S603
            [str(python), "-c", "import probatio; print(probatio.__file__)"],
            cwd=core,
            env=side_environment(side),
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        message = f"The {side.name} side cannot import probatio: {error}"
        raise SetupError(message) from error

    location = Path(completed.stdout.strip()).resolve()
    if not location.is_relative_to(side.probatio_path.resolve()):
        message = (
            f"The {side.name} side imports probatio from {location}, "
            f"not from {side.probatio_path}."
        )
        raise SetupError(message)

    _say(f"The {side.name} side imports probatio from {location}.")


class Runs(Protocol):
    """Something that runs pytest for a side; the tests swap in a stand-in."""

    def run(
        self, side: Side, targets: list[str], label: str, *, rerun: bool = False
    ) -> RunResult:
        """Run the targets against one side."""
        ...


@dataclass(frozen=True)
class Runner:
    """Runs pytest inside the Core checkout, with one side's Probatio."""

    python: Path
    core: Path
    output: Path
    workers: int
    test_timeout: int
    run_timeout: int
    rerun_timeout: int

    def run(
        self, side: Side, targets: list[str], label: str, *, rerun: bool = False
    ) -> RunResult:
        """Run pytest over the targets and read the outcomes it reported.

        Core's own pytest configuration applies (its ``addopts`` included),
        the same way it does in Core's CI. ``--continue-on-collection-errors``
        keeps a module that fails to import from aborting the whole session:
        it is reported as a collection error and compared like a test. A rerun
        goes through one process, no xdist, under its own timeout. The output
        streams into ``<label>.log`` and the outcomes into ``<label>.jsonl``,
        so a run that gets killed still leaves what it got through.
        """
        workers = 0 if rerun else self.workers
        timeout = self.rerun_timeout if rerun else self.run_timeout
        report = self.output / f"{label}.jsonl"
        report.unlink(missing_ok=True)
        command = [
            str(self.python),
            "-m",
            "pytest",
            *targets,
            "-p",
            REPORT_PLUGIN,
            "-p",
            "no:cacheprovider",
            "-q",
            "--no-header",
            "-rfE",
            "--continue-on-collection-errors",
            # Run the whole slice whatever PYTEST_ADDOPTS says: an inherited
            # -x would stop at the first failure and still exit 1, and when
            # that failure breaks both sides the comparison would read clean
            # without ever reaching the rest. Command-line options win.
            "--maxfail=0",
            f"--timeout={self.test_timeout}",
            f"--numprocesses={workers}",
        ]
        _say(f"Running {len(targets)} target(s) against the {side.name} side.")

        # pytest starts in a session of its own, so a timeout ends its whole
        # process group: killing only pytest would leave its xdist workers
        # running against the Core checkout, under the reruns that follow.
        with (
            (self.output / f"{label}.log").open("w") as log,
            subprocess.Popen(  # noqa: S603
                command,
                cwd=self.core,
                env=side_environment(side, report),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            ) as process,
        ):
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _say(f"The {label} run hit its {timeout}s limit.")
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                return RunResult(exit_status=None)

        if not report.is_file():
            return RunResult(exit_status=None)

        # The closing line is written while pytest is still shutting down, so
        # a process that dies after it (an exit status of 3 from a plugin's
        # teardown, say) still left a report that looks finished. Only a
        # process that ended the way its own report says counts as completed.
        result = parse_report(report.read_text(encoding="utf-8"))
        if process.returncode != result.exit_status:
            _say(
                f"The {label} run exited {process.returncode} after reporting "
                f"{result.exit_status}; treating it as not completed."
            )
            return replace(result, exit_status=None)

        return result


def run_differential(
    runner: Runs, pinned: Side, head: Side, targets: list[str]
) -> tuple[dict[str, RunResult], Comparison, Verdict]:
    """Run the slice on both sides, compare, and settle the candidates.

    Raises ``IncompleteRunError`` when a run or a rerun did not complete, or
    when a full run had no test that actually ran.
    """
    results = {}
    for side, label in ((pinned, "pinned"), (head, "head")):
        result = runner.run(side, targets, label)
        results[side.name] = result
        _say(f"{side.name}: {result.summary()}")

        if not (result.completed and result.ran_tests):
            message = (
                f"The {side.name} run did not complete, or no test ran in it "
                f"({result.summary()}); see {label}.log."
            )
            raise IncompleteRunError(message)

    comparison = compare(results[pinned.name], results[head.name])
    candidates = comparison.candidates
    if not candidates or len(candidates) > RERUN_LIMIT:
        return results, comparison, Verdict(new=candidates)

    head_rerun = runner.run(head, candidates, "head.rerun", rerun=True)
    pinned_rerun = runner.run(pinned, candidates, "pinned.rerun", rerun=True)
    for rerun, label in ((head_rerun, "head.rerun"), (pinned_rerun, "pinned.rerun")):
        if not rerun.completed:
            message = f"The {label} did not complete; see {label}.log."
            raise IncompleteRunError(message)

    return results, comparison, settle(pinned_rerun, head_rerun, candidates)


def clear_run_files(output: Path) -> None:
    """Remove the reports and logs an earlier run left in the output directory."""
    for name in _RUN_FILES:
        (output / name).unlink(missing_ok=True)


def write_failures(path: Path, result: RunResult) -> None:
    """Write a side's broken nodes, one ``OUTCOME node`` line each, sorted."""
    broken = result.broken_nodes()
    path.write_text(
        "".join(f"{broken[node]} {node}\n" for node in sorted(broken)),
        encoding="utf-8",
    )


def write_nodes(path: Path, nodes: list[str]) -> None:
    """Write node ids, one per line."""
    path.write_text("".join(f"{node}\n" for node in nodes), encoding="utf-8")


def _list_items(
    nodes: list[str], reasons: Mapping[str, str] | None = None
) -> list[str]:
    """Render nodes as Markdown list items, each with its reason when given."""
    if reasons is None:
        return [f"- `{node}`" for node in nodes]
    return [f"- `{node}`: {reasons[node]}" for node in nodes]


def format_report(  # noqa: PLR0913
    *,
    pinned_version: str,
    results: dict[str, RunResult],
    comparison: Comparison,
    verdict: Verdict,
    listing: Listing,
    known: Mapping[str, str],
    skipped: list[str],
) -> str:
    """Render the outcome as Markdown, for the console and the job summary."""
    lines = [
        "# Home Assistant Core differential",
        "",
        f"Pinned Probatio: `{pinned_version}`, compared with `src` at HEAD.",
        "",
        "| Side | Outcomes per test | Broken |",
        "| ---- | ----------------- | -----: |",
    ]
    lines.extend(
        f"| {name} | {result.summary()} | {len(result.broken_nodes())} |"
        for name, result in results.items()
    )

    inconclusive = sorted({*comparison.inconclusive, *verdict.inconclusive})
    sections = (
        (
            "New failures (break on HEAD, pass on the pinned release)",
            _list_items(listing.unlisted),
        ),
        (
            "Known differences (listed, not counted)",
            _list_items(listing.known, known),
        ),
        (
            "Stale known differences (listed, passing on HEAD or gone)",
            _list_items(listing.stale, known),
        ),
        (
            "Not reproduced on rerun (not counted)",
            _list_items(verdict.not_reproduced),
        ),
        (
            "Inconclusive, no passing pinned baseline (not counted)",
            _list_items(inconclusive),
        ),
        (
            "Fixed on HEAD (broken on the pinned release only)",
            _list_items(comparison.fixed),
        ),
        ("Slice paths missing from this Core checkout", _list_items(skipped)),
    )
    for title, items in sections:
        lines.extend(["", f"## {title}: {len(items)}"])
        if items:
            lines.append("")
            lines.extend(items)

    return "\n".join(lines) + "\n"


def annotate_stale(stale: list[str], known: Mapping[str, str]) -> None:
    """Print a workflow warning per stale entry, under GitHub Actions only.

    A stale entry does not fail the run, so on a green run nobody opens the
    summary; the warning puts it on the run page anyway.
    """
    if not os.environ.get("GITHUB_ACTIONS"):
        return

    for node in stale:
        message = (
            f"Stale known difference, passing on HEAD or gone: {node} ({known[node]})"
        )
        _say(f"::warning::{_escape_workflow_data(message)}")


def _escape_workflow_data(text: str) -> str:
    """Escape what a workflow command would otherwise read as its own syntax."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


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
        "--known-differences",
        type=Path,
        default=KNOWN_DIFFERENCES,
        metavar="PATH",
        help="the intended differences that do not fail the run (default: %(default)s)",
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
        help="seconds each of the two slice runs may take (default: %(default)s)",
    )
    parser.add_argument(
        "--rerun-timeout",
        type=int,
        default=900,
        help="seconds each of the two candidate reruns may take (default: %(default)s)",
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
        return EXIT_CLEAN

    python = (options.python or core / ".venv" / "bin" / "python").absolute()
    output = options.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    clear_run_files(output)

    if options.only:
        targets, skipped = options.only, []
    else:
        targets = existing_slice(core)
        skipped = [path for path in TEST_SLICE if path not in targets]
        for path in skipped:
            _say(f"Skipping {path}: not in this Core checkout.")

    try:
        if not targets:
            message = f"None of the slice exists in {core}."
            raise SetupError(message)

        known = load_known_differences(options.known_differences)
        pinned_version = options.pinned or resolve_pinned_version(core)
        pinned_target = output / "pinned-probatio" / pinned_version
        install_pinned(python, pinned_version, pinned_target)

        pinned = Side(f"pinned ({pinned_version})", pinned_target)
        head = Side("HEAD", options.probatio_src.resolve())
        for side in (pinned, head):
            check_import(python, core, side)

        runner = Runner(
            python=python,
            core=core,
            output=output,
            workers=options.workers,
            test_timeout=options.test_timeout,
            run_timeout=options.run_timeout,
            rerun_timeout=options.rerun_timeout,
        )
        results, comparison, verdict = run_differential(runner, pinned, head, targets)
    except (SetupError, IncompleteRunError) as error:
        print(error, file=sys.stderr)  # noqa: T201
        return EXIT_INCOMPLETE

    listing = hold_against_known(
        verdict.new, known, results[head.name], whole_slice=not options.only
    )
    write_failures(output / "pinned.failed", results[pinned.name])
    write_failures(output / "head.failed", results[head.name])
    write_nodes(output / "new-failures.txt", listing.unlisted)
    write_nodes(output / "stale-known-differences.txt", listing.stale)

    report = format_report(
        pinned_version=pinned_version,
        results=results,
        comparison=comparison,
        verdict=verdict,
        listing=listing,
        known=known,
        skipped=skipped,
    )
    (output / "summary.md").write_text(report, encoding="utf-8")
    _say(report)
    annotate_stale(listing.stale, known)

    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(step_summary).open("a", encoding="utf-8") as summary_file:
            summary_file.write(report)

    return EXIT_NEW_FAILURES if listing.unlisted else EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
