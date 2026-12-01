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

136 of the 142 tests in `tests/helpers/test_config_validation.py` pass against
Probatio. The 6 that fail all assert the exact voluptuous-rendered error string
(`"... for dictionary value @ data[...]"`), which Probatio deliberately renders
differently since ADR-015 (a dotted path, no error-type clause). The `path`
segments, error classes, and bare messages still match; only the rendering
around them differs.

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
is installed with `uv pip install --target` into `results/pinned-probatio/`, and
each run puts its own Probatio first on `PYTHONPATH`. Before the tests start,
each side checks that `import probatio` resolves where it should, so the two
runs cannot quietly test the same code.

A test that fails or errors on HEAD while it passes on the pinned release is a
candidate. Candidates are run again, alone, on both sides. One that fails again
on HEAD and passes again on the pinned release is a new failure. One that does
not reproduce is listed, not counted: Core has its share of flaky and
order-dependent tests, and they should not turn this red.

Tests that fail on both sides are ignored. They point at Core (or at the venv),
not at Probatio.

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
`--probatio-src` tests another source tree. The full slice takes about 15 to 20
minutes per side on four cores.

### Reading the result

Everything lands in `results/` next to the script (git-ignored):

| File                           | What it holds                                           |
| ------------------------------ | ------------------------------------------------------- |
| `summary.md`                   | Both pytest summary lines and every list below          |
| `pinned.failed`, `head.failed` | Every failed or errored test per side, `OUTCOME node`   |
| `new-failures.txt`             | The new failures, one node id per line                  |
| `pinned.log`, `head.log`       | The full pytest output per side                         |
| `*.rerun.log`                  | The output of the candidate reruns, when there were any |

The exit status is 0 without new failures, 1 with them, and 2 when a run could
not complete (an interrupted session, an internal error, or the one-hour run
timeout), because then the lists cannot be compared.

A new failure is a lead, not a verdict. Reproduce it in the Core checkout with
`PYTHONPATH=/path/to/probatio/src .venv/bin/python -m pytest <node id>`, and
decide whether Probatio regressed or Core's test pins behavior Probatio changed
on purpose. The second kind needs a Core change alongside the next Probatio bump,
not a revert.

### In CI

`.github/workflows/home-assistant.yaml` runs it nightly at 02:30 UTC, and on
demand, against Core's `dev` branch. It installs Core with its own and its test
requirements, then only the requirements of the integrations in the slice
(through Core's `script.install_integration_requirements`), not all of
`requirements_all.txt`. The results are uploaded as an artifact, and the summary
shows up on the run page.

It is not a required check, and it does not run on pull requests. It depends on
whatever Core's `dev` branch looks like tonight, so a red run is a reason to look,
not a reason to block a merge. It runs code from
another repository, so it gets a read-only token and no secrets.
