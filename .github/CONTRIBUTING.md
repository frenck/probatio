# Contributing

When contributing to this repository, please first discuss the change you wish
to make via issue, email, or any other method with the owners of this repository
before making a change.

Please note we have a [code of conduct][code-of-conduct]; please follow it in all
your interactions with the project.

AI tools are welcome as an aid, but you are responsible for everything you
submit: review and understand it before opening a pull request. Autonomous agents
are not allowed, and unreviewed AI output will be closed. Read the
[AI Policy][ai-policy] before contributing.

## Issues and feature requests

You've found a bug in the source code, a mistake in the documentation or maybe
you'd like a new feature? You can help us by submitting an issue to our
[GitHub Repository][github]. Before you create an issue, make sure you search
the archive, maybe your question was already answered.

Found a security vulnerability? Do not open a public issue; follow the
[security policy][security] instead.

Even better: You could submit a pull request with a fix or new feature!

## Setting up your environment

This is a pure-Python project managed with [uv][uv] and a [just][just] task
runner. To get started:

```shell
uv sync
```

Common tasks are wrapped in `just`. Run `just` to see what is available. Before
opening a pull request, make sure the checks pass:

```shell
uv run --no-sync just test
uv run --no-sync just lint
uv run --no-sync just typecheck
```

Or run the full gate at once:

```shell
uv run --no-sync just check
```

## Working on the documentation

The documentation checks itself: every Python block in `docs/` is executed in
CI and its output comments are compared against what the code really produces.
If you touch a page with code on it, run the harness before opening a pull
request:

```shell
uv run --no-sync just examples
```

## How Probatio works

Before touching the engine, read the [architecture][architecture] page. It maps
the layers and points at the decision records behind them. Then read
[Life of a validation][life], which follows one schema from construction to a
failing call, through the code generator, naming every function on the way.

## Adding a validator

A new validator touches more places than its own module, and not all of them
fail a test when you forget one. Walk this list. Each step says what catches a
miss; "unenforced" means only review does, so check those twice.

1. **Write the class** in `src/probatio/validators/<group>.py`. Subclass
   `_SafeValidator` (or `_Combinator` when it wraps sub-schemas) and raise only
   `Invalid` subclasses. Enforced: `tests/validators/test_safe_contract.py`
   fuzzes every subclass, and `test_every_safe_validator_subclass_is_covered`
   fails until a validator that needs constructor arguments has an entry in
   `_NEEDS_ARGS`.
1. **Keep a pass-through typed.** A validator that hands its input back types
   `__call__` as `[T](self, value: T) -> T`, or as the narrower type it
   guarantees (a check that only lets a `str` through can return `str`), never
   as `Any`. Enforced:
   `test_a_pass_through_validator_promises_more_than_any` in
   `tests/validators/test_passthrough_typing.py`.
1. **Name a translation key** on every error it raises. Partly enforced:
   `test_every_error_the_library_builds_names_a_key` in `tests/test_messages.py`
   reads the source, and skips a call that passes `**kwargs`, so review those.
1. **Add a new message** to the catalog in `src/probatio/_messages.py` and to
   `docs/src/content/docs/reference/translation-keys.md`. Enforced:
   `test_docs_reference_mirrors_the_catalog` in `tests/test_messages.py`.
1. **Give it a `__repr__`** that reads like the constructor call. Unenforced:
   `tests/validators/test_repr.py` is written by hand.
1. **Expose its sub-schemas** through `__probatio_child_schemas__`, if it holds
   any (`_Combinator` brings it). Partly enforced:
   `test_every_holder_exposes_its_child_schemas` in `tests/test_protocols.py`
   checks the hook exists, not what it returns. A hook returning `()` passes and
   hides a `Self` inside, so add a case to
   `test_child_schemas_returns_the_raw_children` in the same file.
1. **Export it from the validators package**: import it in
   `src/probatio/validators/__init__.py` and list it in `__all__`. Partly
   enforced: ruff's `F401` flags an import left out of `__all__`, but nothing
   notices a missing import.
1. **Export it from the package root**, the same way in
   `src/probatio/__init__.py`. Partly enforced, as above. Once it is exported,
   `test_public_surface_snapshot` in `tests/test_public_surface.py` fails until
   you run `pytest --snapshot-update` and commit the snapshot diff.
1. **Add a codec matrix row** in `tests/codecs/codec_rows.py`, then run
   `just codec-matrix`, which also regenerates the codec coverage reference
   page. Enforced: `test_every_public_building_block_has_a_row`,
   `test_matrix_matches_expectations`, `test_narrower_cells_name_a_reason` and
   `test_coverage_page_mirrors_the_expectations` in
   `tests/codecs/test_codec_completeness.py`.
1. **Teach the encoders to render it**: `_convert_validator` and friends in
   `src/probatio/codecs/jsonschema/_encode.py`, the same in `openapi.py` and
   `fields.py`, and logic both encoders share in `_shared.py`. Unenforced: an
   unknown validator renders as `{}` in JSON Schema and OpenAPI and raises in
   `to_field_list`, and the matrix pins that as `open` or `raises:ValueError`
   without objecting. Read the expectations diff.
1. **Register a voluptuous name with the shim**, and only a voluptuous name, in
   `src/probatio/_vol_shim/_surface.py`. Enforced:
   `test_shim_exposes_only_voluptuous_surface` and
   `test_probatio_only_names_are_not_importable_via_the_shim` in
   `tests/test_compat.py`.
1. **Document it** in `docs/src/content/docs/reference/index.md`,
   `reference/builtins-by-role.md` and `guides/validators.md`, plus
   `reference/compatibility-matrix.md` for a voluptuous name. Unenforced: only
   the examples you write get checked, by `just examples`. The codec coverage
   page groups its rows by `builtins-by-role.md`, so run `just codec-matrix`
   again after editing that page.
1. **Test it** in `tests/validators/test_<group>.py`, and against voluptuous in
   `tests/test_conformance.py` for a voluptuous name. The 100% coverage gate
   catches untested lines; the voluptuous comparison is unenforced.
1. **Add it to the fuzz vocabularies** (optional): `tests/strategies.py`,
   `tests/validators/test_fuzz_new_validators.py`, `fuzz/fuzz_schema.py`.
   Unenforced.
1. **Inline it in generated code** (optional, only for a hot validator): an
   emitter in `_emitters()` in `src/probatio/_codegen.py`. Unenforced;
   `just test-compiled` checks parity only for what the suite already
   exercises.
1. **Label the pull request.** Enforced: the `Verify` check in
   `.github/workflows/pr-labels.yaml`.

## Changing a codec

Every public validator is rendered through `to_json_schema`, `to_openapi` and
`to_field_list` by the codec completeness test, which pins how each rendering
compares to what the schema accepts. After an intended change to how something
renders, regenerate the pinned classes and review the diff:

```shell
uv run --no-sync just codec-matrix
```

A document that rejects a value the schema accepts needs a named reason in
`tests/codecs/codec_expectations.json`, from the closed set `REASONS` in
`tests/codecs/codec_matrix.py`. If none fits, the encoder has a bug. The same
recipe regenerates `docs/src/content/docs/reference/codec-coverage.md` from the
expectations; do not edit that page by hand.

## Pull request process

1. Search our repository for open or closed [pull requests][prs] that relate
   to your submission. You don't want to duplicate effort.

1. Make sure tests cover your change and the full check suite passes locally. A
   pull request cannot be merged unless CI is green.

1. You may merge the pull request once you have the sign-off of another
   developer, or if you do not have permission to do that, you may request the
   reviewer to merge it for you.

[ai-policy]: https://github.com/frenck/probatio/blob/main/AI_POLICY.md
[architecture]: https://probatio.frenck.dev/project/architecture/
[code-of-conduct]: https://github.com/frenck/probatio/blob/main/.github/CODE_OF_CONDUCT.md
[github]: https://github.com/frenck/probatio/issues
[just]: https://github.com/casey/just
[life]: https://probatio.frenck.dev/project/life-of-a-validation/
[prs]: https://github.com/frenck/probatio/pulls
[security]: https://github.com/frenck/probatio/blob/main/.github/SECURITY.md
[uv]: https://github.com/astral-sh/uv
