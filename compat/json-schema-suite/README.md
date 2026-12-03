# JSON Schema test suite conformance

`from_json_schema` decodes documents Probatio did not write. The broadest check
of how it reads them is the official
[JSON-Schema-Test-Suite](https://github.com/json-schema-org/JSON-Schema-Test-Suite):
thousands of small schemas, each with instances the specification says are valid
or invalid. This directory runs that suite against the decoder and pins the
result, so a decoder change that alters conformance fails loudly.

It runs in CI on every pull request, and locally with one command.

## How it works

`fetch_suite.py` checks the suite out with git into `suite/` (git-ignored, not
vendored), at commit `e2a68a15cd490750fd6b95e604e4054d7d978d1f`. GitHub tarballs
are not byte-stable, so the commit id is the pin. A checkout already sitting
clean at that commit is left alone.

`conformance.py` runs the required tests (`validation/tests/*.json`, not
`optional/` or `proposals/`) once per dialect: draft 7, 2019-09 and 2020-12. A
test case runs under a dialect when its `compatibility` property says so, judged
with the suite's own `isCompatible` rules. Each test lands in one bucket:

- `pass`: the decoded schema agrees with the suite.
- `wrong-accept`: it accepted an instance the suite says is invalid. That is a
  widening: the decoder let through what the document forbids.
- `wrong-reject`: it rejected an instance the suite says is valid. That is a
  narrowing.
- `refused`: `from_json_schema` raised `SchemaError`. The decoder fails closed
  on what it cannot honor, by design, so this is not a failure.
- `crash`: anything else escaped, including a `RecursionError`.

`test_json_schema_suite.py` holds the run to `expectations.json`:

1. Zero crashes, always.
2. Zero wrong-accepts, always. Neither of these can be pinned.
3. The wrong-rejects are exactly the pinned ones. A new narrowing fails, and so
   does a pinned one that starts passing.
4. The refusal counts (per file, per reason) and the pass count match.
5. Every pinned wrong-reject carries a reason.

### Format

A test case tagged `format-assertion` is skipped. Every one of them is a bare
`{"format": ...}` with no `type`, and `from_json_schema` reads a typeless
`format` as an annotation. That is the required default for 2019-09 and
2020-12, and draft 7 leaves format assertion optional. Beside `type: string`
the decoder does assert the formats it recognizes (like `date-time`, `email`,
`uuid`), but the suite's required tests never put a format there, so this lane
does not cover that. The decoder's own tests do. Test cases tagged
`format-annotation` run like any other.

### External schemas

The decoder resolves local JSON pointers only, and the runner does not register
the `externalSchemas` a test case carries. They are counted like every other
test, with no special case. Almost all of them refuse (`non-local-$ref`, two
under 2020-12 on `unsupported-keyword`). The exception is the vocabulary cases,
which only name a remote metaschema in `$schema`: the decoder ignores `$schema`,
so those decode, and one test each under 2019-09 and 2020-12 is a pinned
wrong-reject.

## Running it

From a Probatio checkout whose venv has Probatio installed:

```bash
uv run --no-sync just json-schema-suite
```

The recipe fetches the suite and runs the test with `-o addopts=""`, which drops
Probatio's own coverage options. The test stays out of `just test`, which only
collects `tests/`.

## Updating the expectations

After an intended decoder change, or a bump of the pinned commit in
`fetch_suite.py`, regenerate and review the diff:

```bash
uv run --no-sync just json-schema-suite-update
```

The file is sorted and indented, so the diff names exactly what moved. Each
dialect holds its `pass` count, its `refused` counts by file and reason, and its
`wrong-reject` tests by file, test case and test. A wrong-reject's value is a
short reason, written by hand. Regenerating keeps every reason already there
and writes `null` for a new one, which the test refuses until someone names it.

A crash or a wrong-accept is never written: the update stops and lists them.
Fix the decoder instead.

Run `conformance.py` without arguments to print the numbers below.

## Result

At the pinned commit:

| Dialect | pass | wrong-reject | refused | wrong-accept | crash | skipped (format-assertion) |
| ------- | ---: | -----------: | ------: | -----------: | ----: | -------------------------: |
| draft 7 |  787 |            4 |     241 |            0 |     0 |                        683 |
| 2019-09 |  894 |            4 |     454 |            0 |     0 |                        751 |
| 2020-12 |  946 |            4 |     443 |            0 |     0 |                        763 |

Three of the four wrong-rejects per dialect share one cause: outside any
combinator, the decoder reads a declared `properties` set as a closed object,
Probatio's strict default, where JSON Schema leaves an object open unless
`additionalProperties` says otherwise. Inside `allOf`, `anyOf`, `oneOf` and
`not` objects read open, as the spec says, so the combinator cases pass. The
fourth is, under draft 7, a `$ref` with sibling keywords (draft 7 ignores the
siblings, the decoder applies them), and under 2019-09 and 2020-12, a remote
metaschema that turns validation off.

The refusals by reason:

| Reason                | draft 7 | 2019-09 | 2020-12 |
| --------------------- | ------: | ------: | ------: |
| `unsupported-keyword` |     119 |     319 |     326 |
| `non-local-$ref`      |      61 |      71 |      98 |
| `items-array-form`    |      55 |      58 |       0 |
| `regex-not-python`    |       4 |       4 |      17 |
| `duplicate-anchor`    |       0 |       2 |       2 |
| `missing-anchor`      |       2 |       0 |       0 |

The two anchor reasons are deliberate. `duplicate-anchor` is one name declared
twice, once in an embedded resource under a nested `$id`: the decoder reads the
document as one resource, so it refuses rather than pick one. `missing-anchor`
is the draft 7 spelling of an anchor, `$id: "#foo"`, which the decoder does not
read as one.
