# probatio task runner. See every recipe with `just --list`.
#
# First time:   uv sync && source .venv/bin/activate   (then `just <recipe>`)
# Or without activating, prefix any recipe: `uv run --no-sync just <recipe>`.
#
# Recipes use the uv-managed environment and assume `just setup` has run once.
# Versions live only in pyproject.toml / uv.lock.

# Show the list of recipes.
default:
    @just --list

# Install all development dependencies into the uv-managed environment, including
# every workspace package under packages/.
setup:
    uv sync --all-packages

# Run the test suite. Extra args pass through, e.g. `just test -k schema`.
test *args:
    uv run --no-sync pytest {{args}}

# Run the deterministic behavioral suite with schema compilation forced on, to
# prove the compiled engine matches the interpreted one across the whole surface.
# The conftest skips the property-based, fuzz, and compile-specific tests; no
# coverage gate (the compiled path is a parity check, not a coverage one).
test-compiled:
    uv run --no-sync pytest --compiled -o addopts="" -p no:cacheprovider

# Run the deterministic behavioral suite the way a large application runs
# probatio: schemas build on first use and compile once they prove hot, with the
# call threshold lowered so the suite crosses it. The conftest skips the tests
# that need an eager, interpreted schema; no coverage gate here either.
test-lazy-auto:
    uv run --no-sync pytest --lazy-auto -o addopts="" -p no:cacheprovider

# Run the workspace packages' own suites (the core coverage gate does not apply).
test-packages:
    uv run --no-sync pytest packages/pytest-probatio/tests -o addopts=""

# Regenerate tests/codecs/codec_expectations.json after an intended codec change,
# and the codec coverage reference page generated from it. Keeps every narrowing
# reason already named; a new narrower cell gets a null reason, which the
# completeness test refuses until someone names it.
codec-matrix:
    uv run --no-sync python -m tests.codecs.codec_matrix --update
    uv run --no-sync python -m tests.codecs.codec_page --update

# Lint and format-check Python (read-only; use `just fmt` to fix).
lint:
    uv run --no-sync ruff check .
    uv run --no-sync ruff format --check .

# Auto-format Python in place.
fmt:
    uv run --no-sync ruff check --fix .
    uv run --no-sync ruff format .

# Type-check with both mypy and ty. tests/test_typing.py holds `assert_type`
# regressions, so it is checked along with the package.
typecheck:
    uv run --no-sync mypy src/probatio tests/test_typing.py
    uv run --no-sync ty check src/probatio tests/test_typing.py
    uv run --no-sync mypy packages/pytest-probatio/src

# Spell-check the codebase (codespell; config in pyproject.toml).
spellcheck:
    uv run --no-sync codespell

# Audit the GitHub Actions workflows for security issues (zizmor, pedantic).
zizmor:
    uv run --no-sync zizmor .github/workflows/ --persona=pedantic

# Run every pre-commit hook via prek (the exact set CI runs): ruff, mypy, ty,
# codespell, zizmor, actionlint, prettier, file hygiene. Pass a hook id to run
# just one, e.g. `just precommit actionlint`.
precommit *args:
    uvx prek run {{args}} --all-files

# Measure test coverage and report missing lines.
coverage:
    uv run --no-sync pytest --cov --cov-report=term-missing --cov-report=xml

# Print a rough probatio vs voluptuous throughput comparison.
bench:
    uv run --no-sync python bench/bench.py

# Print a rough dataclass construction comparison against mashumaro.
bench-dataclass:
    uv run --no-sync python bench/bench_dataclass.py

# Print the cross-library "rest of the world" comparison (dict to object).
bench-world:
    uv sync --group bench-world
    uv run --no-sync python bench/bench_world.py

# Render the benchmark charts (themed to the docs) into docs/public/benchmarks.
charts:
    uv sync --group bench-world
    cd bench && uv run --no-sync python charts.py

# cProfile a code generator or generated validator (see bench/profiling.py for targets).
profile target="run-config":
    uv run --no-sync python bench/profiling.py cprofile {{ target }}

# Run the CodSpeed benchmarks (walltime locally; tracked in CI).
codspeed:
    uv sync --group codspeed
    uv run --no-sync pytest bench --codspeed --no-cov -o addopts=""

# Run every documented Python example and verify its output comments.
examples:
    uv run --no-sync python docs/verify_examples.py

# Fuzz the atheris harnesses (each for `seconds`, default 30). Runs on an isolated
# Python 3.13 env: atheris has no 3.14 wheel, and the oss-fuzz CI image is 3.11, so
# this is the path that actually exercises the harnesses. A crash fails the recipe
# and leaves a gitignored crash-* file to reproduce. So does an input that runs
# for longer than the timeout, as a timeout-* file: that is how a hang is found,
# which the libFuzzer default of twenty minutes per input would never report.
fuzz seconds='30':
    #!/usr/bin/env bash
    set -euo pipefail
    for harness in fuzz/fuzz_*.py; do
      echo "=== ${harness} ({{seconds}}s) ==="
      uv run --no-project --isolated --python 3.13 \
        --with 'atheris==3.1.0' --with-editable . \
        python "${harness}" -max_total_time={{seconds}} -timeout=25 -artifact_prefix=./
    done

# Run Home Assistant's config_validation suite against probatio (set HOME_ASSISTANT_CORE to a core checkout).
ha-proof:
    #!/usr/bin/env bash
    set -euo pipefail
    core="${HOME_ASSISTANT_CORE:-}"
    if [ -z "${core}" ]; then
      echo "Set HOME_ASSISTANT_CORE to a Home Assistant 'core' checkout." >&2
      exit 1
    fi
    uv pip install --python "${core}/.venv" -e .
    cd "${core}"
    PYTHONPATH="{{justfile_directory()}}/compat/home_assistant" \
      .venv/bin/python -m pytest tests/helpers/test_config_validation.py \
      -p probatio_vol_swap -q

# Run a validation-heavy slice of Home Assistant Core's tests against the probatio
# Core pins and against this checkout's src; fails only on new failures. Pass the
# Core checkout (with its .venv set up) or set HOME_ASSISTANT_CORE. Extra args
# pass through, like `--only tests/helpers/test_selector.py`. The arguments reach
# the script as "$@", one by one, so a path with a space in it stays one argument.
[positional-arguments]
home-assistant-differential core=env("HOME_ASSISTANT_CORE", "") *args:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "${1:-}" ]; then
      echo "Pass a Home Assistant 'core' checkout, or set HOME_ASSISTANT_CORE." >&2
      exit 1
    fi
    uv run --no-sync python compat/home_assistant/core_differential.py "$@"

# Run voluptuous's own 0.16.0 test suite against probatio (the drop-in proof).
# The upstream file is fetched at a pinned commit and checksum, not vendored; the
# conftest next to it marks the documented deviations as strict xfails.
compat-voluptuous:
    uv run --no-sync python compat/voluptuous/fetch_upstream.py
    uv run --no-sync pytest compat/voluptuous/tests.py -o addopts="" -p no:cacheprovider

# Run from_json_schema against the official JSON-Schema-Test-Suite (draft 7,
# 2019-09, 2020-12). The suite is checked out at a pinned commit, not vendored;
# the verdicts are pinned in compat/json-schema-suite/expectations.json.
json-schema-suite:
    uv run --no-sync python compat/json-schema-suite/fetch_suite.py
    uv run --no-sync pytest compat/json-schema-suite/test_json_schema_suite.py -o addopts="" -p no:cacheprovider

# Regenerate the JSON Schema suite expectations after an intended decoder change.
# Keeps every wrong-reject reason already written; a new one gets a null reason,
# which the test refuses until someone names it.
json-schema-suite-update:
    uv run --no-sync python compat/json-schema-suite/fetch_suite.py
    uv run --no-sync python compat/json-schema-suite/conformance.py --update

# Build the documentation site.
docs:
    cd docs && npm ci && npm run build

# Serve the docs with live reload.
docs-dev:
    cd docs && npm ci && npm run dev

# Run the full local gate (CI parity): all pre-commit hooks, the suite, the
# workspace packages, and docs.
check: precommit
    uv run --no-sync pytest -q
    uv run --no-sync pytest packages/pytest-probatio/tests -o addopts=""
    uv run --no-sync python docs/verify_examples.py

# Remove build and tooling artifacts.
clean:
    rm -rf dist build .pytest_cache .ruff_cache .mypy_cache .ty htmlcov .coverage coverage.xml
    find . -type d -name __pycache__ -exec rm -rf {} +
