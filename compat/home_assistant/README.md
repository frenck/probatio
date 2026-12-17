# Home Assistant drop-in proof

The real compatibility target for Probatio is Home Assistant: its
`config_validation` helper is the largest and most demanding voluptuous consumer.
This directory holds a small harness that runs Home Assistant's own
`config_validation` test suite with `voluptuous` swapped out for Probatio, so the
drop-in promise is measured against the actual tests, not a paraphrase of them.

It is not part of Probatio's CI (it needs a Home Assistant checkout), but it is
kept here so the proof is reproducible.

## How it works

`probatio_vol_swap.py` is a tiny pytest plugin that calls
`probatio.compat.install_as_voluptuous()` before collection. That shipped helper
aliases `voluptuous` (and the submodules Home Assistant's dependencies reach into)
to Probatio in `sys.modules`, including a behavior-compatible
`voluptuous.schema_builder._compile_scalar`, because `annotatedyaml` imports that
voluptuous internal directly (a genuine drop-in finding: the public API alone is
not the whole surface). The mechanism lives in the library, so this plugin is
just the seam that activates it for the test run.

## Running it

From a Home Assistant `core` checkout whose virtualenv has Probatio installed
(`uv pip install --python .venv -e /path/to/probatio`):

```bash
PYTHONPATH=/path/to/probatio/compat/home_assistant \
  .venv/bin/python -m pytest tests/helpers/test_config_validation.py \
  -p probatio_vol_swap -q
```

## Result

Before Core switched to Probatio (2026.9), 136 of the then 142 tests in
`tests/helpers/test_config_validation.py` passed against Probatio. The 6 that
failed all asserted the exact voluptuous-rendered error string
(`"... for dictionary value @ data[...]"`), which Probatio deliberately renders
differently since ADR-015 (a dotted path, no error-type clause). The `path`
segments, error classes, and bare messages matched; only the rendering around
them differed.

Core's tests are written against Probatio now. On 2026-12-02 the same command
against a Core checkout gave 546 passed and 4 xfailed. The 4 are Core's own strict
`xfail` marks: a rebuilding mapping schema returns a new `NodeDictClass` without
the `__config_file__` and `__line__` slots the input carried (voluptuous does
the same).

Getting there surfaced (and fixed) several real compatibility gaps that pure unit
tests had not:

- `Remove(key): value_schema` must still validate the value; only a value that
  validates is dropped, otherwise the key falls through to the extra-key policy.
- `Email`, `Url`, and `FqdnUrl` are factories (`Url()` returns the validator),
  matching voluptuous, not direct validators.
- A failed mapping _value_ error is tagged `error_type = "dictionary value"`
  (the attribute is kept even though `str(error)` no longer renders it).
- `All` and `Any` raise `MultipleInvalid` on failure (a bare `AllInvalid` /
  `AnyInvalid` only when a custom `msg` is given), and `Any` surfaces the branch
  error that reached the deepest path rather than a generic message.

## Core differential

Home Assistant Core now imports Probatio directly and pins a released version.
The question that matters before a release is no longer "does Probatio stand in
for voluptuous?" but "does Probatio at HEAD break anything Core's tests rely on?".
`core_differential.py` answers that.

### What it does

It runs a validation-heavy slice of Core's own test suite twice, in the same
Core virtualenv:

1. against the Probatio release Core pins, read from
   `homeassistant/package_constraints.txt` (or the `pyproject.toml`
   dependencies as a fallback);
2. against Probatio from this repository's `src`.

Neither run changes what the Core virtualenv has installed. The pinned release
is installed with `uv pip install --target` into
`results/pinned-probatio/<version>/` (and reused from there next time), and each
run puts its own Probatio first on `PYTHONPATH`. Before the tests start, each
side checks that `import probatio` resolves where it should, so the two runs
cannot quietly test the same code.

The outcomes do not come from pytest's terminal output. `differential_report.py`
is a small pytest plugin, loaded with `-p differential_report` from this
directory (nothing is installed), that writes every test's exact node id, phase
and outcome (passed, failed, error, skipped, xfailed, xpassed) as JSON lines,
plus every module that failed to collect or was skipped whole, plus a closing
line with pytest's exit status. A test's outcome is its worst phase: a call that passed with a teardown
that errored is an error.

How a test that broke on HEAD (failed, errored, or its module failed to collect)
is judged:

- **Broken on both sides:** ignored. It points at Core (or at the venv), not at
  Probatio.
- **Passed on the pinned side:** a candidate. Candidates are run again, alone,
  one process per side.
  - Broken again on HEAD and passed again on the pinned side: a **new failure**.
  - Not broken again on HEAD, or broken on the pinned side this time: **not
    reproduced**. Listed, not counted: Core has its share of flaky and
    order-dependent tests, and they should not turn this red.
  - Broken again on HEAD, but without a pass on the pinned side: inconclusive.
- **No pass on the pinned side** (skipped, xfailed, xpassed, or not there at
  all): **inconclusive**. There is no passing baseline to regress from, so it is
  listed and not counted.

For a module that failed to collect on HEAD, the baseline is the same module on
the pinned side: it collected, at least one of its tests passed, and none broke.

Two exceptions to the rerun. With more than 100 candidates the rerun is skipped
and every candidate counts as a new failure (exit 1): a break that size is not
flakiness, and rerunning it alone would take longer than the slice. And a rerun
that does not complete (a timeout, a crash, an interrupted session) settles
nothing: the run exits 2, with the rerun logs kept.

The slice lives in `TEST_SLICE` at the top of the script: the helpers that build
and run schemas, the config loader, and the integrations that lean hardest on
schemas or export them. A path that no longer exists in the Core checkout is
skipped and listed, since Core moves tests around.

### Running it

You need a Core checkout with a working `.venv` (Core's own
`script/setup` gives you one) and `uv` on your `PATH`:

```bash
uv run --no-sync just home-assistant-differential /path/to/core
```

Or set `HOME_ASSISTANT_CORE` and leave the argument out. Extra arguments pass
through to the script: `--only tests/helpers/test_selector.py` runs one path
instead of the whole slice, `--workers` sets the pytest-xdist worker count
(default 3), `--pinned 0.12.0` compares with another release, and
`--probatio-src` tests another source tree, and `--run-timeout` and
`--rerun-timeout` cap each run in seconds (defaults 3600 and 900). The full
slice takes about 15 to 20 minutes per side on four cores.

### Reading the result

Everything lands in `results/` next to the script (git-ignored, or wherever
`--output` points). Each invocation first removes the reports and logs an
earlier one left there, so nothing stale sits beside a run that stopped early.
Only the pinned install is kept. Clearing one directory, rather than writing a
new one per run, keeps the place to look (and the CI artifact path) fixed.

| File                           | What it holds                                                |
| ------------------------------ | ------------------------------------------------------------ |
| `summary.md`                   | The outcome counts per side and every list described above   |
| `pinned.failed`, `head.failed` | Every broken test or module per side, `OUTCOME node`         |
| `new-failures.txt`             | The new failures not in the known differences, one per line  |
| `stale-known-differences.txt`  | The stale known differences, one node id per line            |
| `pinned.log`, `head.log`       | The full pytest output per side, written as the run goes     |
| `pinned.jsonl`, `head.jsonl`   | The plugin's outcome lines per side, written as the run goes |
| `*.rerun.log`, `*.rerun.jsonl` | The same for the candidate reruns, when there were any       |

The exit status:

- **0:** no new failures outside the known differences. Known differences,
  stale entries, inconclusive and not-reproduced tests do not change that.
- **1:** at least one new failure that is not listed, or more than 100
  candidates that are not all listed.
- **2:** the comparison means nothing. Setup failed (no exact `probatio==` pin
  in Core, the pinned install failed, a side imports Probatio from the wrong
  place, the known differences do not load), or a slice run or a rerun did
  not complete (an interrupted session, an internal error, a timeout), or a
  slice run had no test that actually ran, like when every module fails to
  collect. The reason goes to stderr.

A new failure is a lead, not a verdict. Reproduce it in the Core checkout with
`PYTHONPATH=/path/to/probatio/src .venv/bin/python -m pytest <node id>`, and
decide whether Probatio regressed or Core's test pins behavior Probatio changed
on purpose. The second kind needs a Core change alongside the next Probatio bump,
not a revert, and an entry in `known_differences.txt` until then.

### Known differences

Sometimes Probatio changes on purpose, and a Core test still pins the old
behavior (a snapshot of `to_openapi` output, an exact error message). That test
breaks on HEAD and passes on the pinned release, so it is a new failure, and it
stays one every night until Core bumps its Probatio pin and updates the test.

`known_differences.txt`, next to the script, lists those tests so they do not
keep the nightly red. One entry per line, the exact pytest node id, then a `#`
after whitespace, then the reason:

```text
tests/helpers/test_llm.py::test_selector_serializer  # to_openapi output changed; Core's snapshot pins the older output.
```

Blank lines and lines starting with `#` are comments. The reason is required,
and a node listed twice is a mistake: either one stops the run with exit 2
before anything runs. `--known-differences PATH` reads another file.

A new failure that is listed moves to its own section of the summary, with its
reason, and does not count. A listed test that passes on HEAD is stale, and so
is one the whole slice ran without (Core renamed or dropped it). Stale entries
get their own section too, and under GitHub Actions a warning each on the run
page, so a green run still shows them. They do not fail the run. A listed test
that still breaks on HEAD without being a confirmed new failure, or was
skipped, or sits in a module that failed to collect or was skipped whole, or
(with `--only`) was not run, is left alone: none of those says the difference
is gone.

The list is meant to be short-lived. Clear the entries when Core bumps its
Probatio pin: by then Core's tests match the new behavior, and every entry
still listed shows up as stale.

### In CI

`.github/workflows/home-assistant.yaml` runs it nightly at 02:30 UTC, and on
demand, against Core's `dev` branch. It installs Core with its own and its test
requirements, then only the requirements of the integrations in the slice
(through Core's `script.install_integration_requirements`), not all of
`requirements_all.txt`. The results are uploaded as an artifact, and the summary
shows up on the run page. Every long step has its own time limit inside the
job's, and the upload runs regardless, so a run that ran out of time still
leaves its logs. The numbers are in a comment at the top of the job.

It is not a required check, and it does not run on pull requests. It depends on
whatever Core's `dev` branch looks like tonight, so a red run is a reason to look,
not a reason to block a merge. It runs code from
another repository, so it gets a read-only token and no secrets.
