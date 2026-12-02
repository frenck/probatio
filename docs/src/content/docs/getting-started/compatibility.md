---
title: Compatibility
description: How Probatio stays compatible with voluptuous, the compatibility shim, and where it deviates on purpose.
---

Probatio targets behavioral compatibility with voluptuous 0.16.0. The public
surface mirrors it: the same names, the same signatures, the same semantics. See
the [API reference](/reference/) for the full surface. For most code, the only
change is the import line.

## The compatibility shim

Most code uses voluptuous through its public API. There, swapping
`import voluptuous` for `import probatio` is enough, and your schemas keep
working.

Some dependencies are harder. They import voluptuous _internals_, not just the
public names. A real example is `annotatedyaml`, which imports
`voluptuous.schema_builder._compile_scalar`. You cannot edit that code, and a
plain import swap does not reach it.

For that case, Probatio ships `install_as_voluptuous` in `probatio.compat`. Call
it once, very early in process startup, before anything imports voluptuous. It
registers Probatio (and a small set of voluptuous-shaped submodules, including
`schema_builder` with the `_compile_scalar` internal) into `sys.modules` under
the `voluptuous` name. Every later `import voluptuous`, including the ones inside
your dependencies, then resolves to Probatio for the rest of the process.

<!-- verify: skip -->

```python
from probatio.compat import install_as_voluptuous

install_as_voluptuous()
```

The call is idempotent but has no teardown. It shadows a real voluptuous that
was already imported, and it aliases process-wide, so it is meant for an
application or a test harness that owns the process. Do not call it from library
code that others import.

:::caution[Process-wide]
`install_as_voluptuous` mutates `sys.modules` for the whole process. Call it from
your application entry point, not from a library, and call it before the first
`import voluptuous` anywhere in the process.
:::

## Intentional deviations

Compatibility is the target. Some behaviors still differ on purpose. These are
the ones most code notices; the
[compatibility matrix](/reference/compatibility-matrix/#intentional-deviations)
has the complete list, including the corners where Probatio skips a voluptuous
internal:

- `str(error)` renders a dotted path and drops the error-type clause (ADR-015).
  voluptuous's `expected int for dictionary value @ data['server']['port']`
  reads `expected int at 'server.port'` in Probatio, with sequence indices as
  `[n]`. A non-mapping is rejected as "expected a mapping" rather than
  "expected a dictionary". The attributes (`path`, `msg`, `error_message`,
  `error_type`) are unchanged, so only code that string-matches `str(error)`
  notices.
- Recursive `Self` on cyclic or very deep data raises a clean `Invalid` instead
  of letting Python crash with a `RecursionError`. You get a validation error
  with a path, not a stack overflow.
- `from_json_schema` treats its input as untrusted. It refuses a catastrophically
  backtracking `pattern` and a pathologically deep document rather than hanging or
  overflowing the stack.
- A missing complex required key (`Required(Any("a", "b"))`, "at least one of
  these keys") raises one clear error. voluptuous 0.16.0 additionally emits a
  redundant `required key not provided` for the same key; Probatio reports it
  once. The first, meaningful error matches voluptuous.
- Any `Mapping` is accepted, not only `dict`. A `MappingProxyType`, a multidict,
  or any custom mapping validates and returns a plain `dict`, where voluptuous
  rejects it. A genuine `dict` subclass is preserved as its own class, matching
  voluptuous, so a Home Assistant `NodeDictClass` keeps its type across
  validation. Like voluptuous, a mapping schema builds a new instance and does
  not copy attributes such as its `__line__` slot. A strict superset, so dict
  code is unaffected.
- A callable validator that raises `ValueError("reason")` keeps the reason in
  the error ("not a valid value: reason"), where voluptuous drops it. A
  `ValueError` with no message still reads "not a valid value".
- An `enum` member works as a scalar schema and as a mapping key (matched by
  equality), where voluptuous 0.16.0 rejects it with `SchemaError`. Upstream adds
  this in [PR #537](https://github.com/alecthomas/voluptuous/pull/537); Probatio already has it, which Home Assistant relies on for
  its `StrEnum`/`IntEnum` service and attribute names.
- Built-in validators never leak a raw exception on a wrong-typed value:
  `Replace("a", "b")(42)` raises `MatchInvalid` rather than the `TypeError` from
  `re.sub`, and `Number()` on `None`/`dict`/`set`/`bytes`/an empty sequence
  raises `Invalid`. voluptuous fixes the same edges upstream in [PR #540](https://github.com/alecthomas/voluptuous/pull/540) and
  [PR #539](https://github.com/alecthomas/voluptuous/pull/539).
- `extend` accepts another `Schema`, merging its keys and preserving its
  `required` intent (its `extra` must match the result's). voluptuous 0.16.0
  raises an `AssertionError`; it is added upstream in [PR #538](https://github.com/alecthomas/voluptuous/pull/538).
- Validating a list reports every failing item, each with its index, where
  voluptuous 0.16.0 stops at the first failing nested item (open request,
  [issue #171](https://github.com/alecthomas/voluptuous/issues/171)). The
  diagnostics are more complete; error-iterating code is unaffected.
- A set schema (`{Coerce(int)}`) transforms its elements like a list schema does,
  so a `Coerce` coerces. voluptuous returns the set untransformed (bug,
  [issue #400](https://github.com/alecthomas/voluptuous/issues/400)).
- A failing `Any` with concrete branches lists them ("expected int or str or
  None") as `AnyInvalid`, where voluptuous reports only the first branch or "not
  a valid value" ([issue #412](https://github.com/alecthomas/voluptuous/issues/412)). A validator branch keeps surfacing its own error.

Where Probatio diverges, it tells you with a normal error, not a crash.

## Long-standing voluptuous issues

Some voluptuous issues have been open for years. Probatio already handles the
ones below. Each is still open upstream, and voluptuous 0.16.0 behaves as the
report describes. The deviations above cover three more: issues #171, #400,
and #412.

- **A list of nested element schemas
  ([issue #142](https://github.com/alecthomas/voluptuous/issues/142)).**
  `Schema([{1: str}, {2: str}])` rejects `[{1: "one"}, {2: "two"}]` in
  voluptuous: the second item fails inside the first candidate, and the second
  candidate is never tried. Upstream calls this documented behavior. Probatio
  tries every candidate, so the list validates. The
  [compatibility matrix](/reference/compatibility-matrix/#intentional-deviations)
  has the details.
- **An exclusive group that must hold a key
  ([issue #115](https://github.com/alecthomas/voluptuous/issues/115)).**
  voluptuous has no way to say "exactly one of these keys".
  `Exclusive("project_id", "project", required=True)` makes an empty group an
  error.
- **A default for an exclusive group
  ([issue #245](https://github.com/alecthomas/voluptuous/issues/245)).**
  `Exclusive("foo", "group", default=42)` fills `foo` when no key of the group
  is present. The upstream workaround wraps the marker in an `Optional` with a
  default, which puts the marker object in the output as the key. Probatio
  rejects that nesting with a `SchemaError` when the schema is built.
- **A key that must be absent
  ([issue #193](https://github.com/alecthomas/voluptuous/issues/193)).**
  `{Forbidden("password"): object}` rejects the key when it is present, also
  in a schema with `extra=ALLOW_EXTRA` that accepts every other unknown key.
- **At least one key of a group
  ([issue #126](https://github.com/alecthomas/voluptuous/issues/126)).**
  `AtLeastOne("onetwo", "threefour")`, placed in an `All` beside the mapping
  schema, requires one of the keys. `AtMostOne`, `ExactlyOne`, and `AllOrNone`
  cover the other combinations from that thread. They are validators on the
  whole mapping, not key markers as the issue sketched.
- **The failing validator's arguments on the error
  ([issue #301](https://github.com/alecthomas/voluptuous/issues/301)).**
  Every built-in error carries a stable `translation_key` and the
  `placeholders` its message uses. `Range(min=0, max=10)` against `42` gives
  `range_max` and `{"max": 10}`. You get the bound that failed, not every
  argument the validator was built with. The
  [errors reference](/reference/errors/#the-fields-on-invalid) lists the fields.
- **Rules across several keys
  ([issue #281](https://github.com/alecthomas/voluptuous/issues/281)), partly.**
  `Check(predicate, msg)` and `RequiredIf`, `RequiredWith`, and
  `RequiredWithout` cover the common cases as validators on the whole mapping,
  with your message and without leaking an exception from the predicate. The
  `RequiredIf` family reports the missing key's path; a failed `Check` points at
  the mapping. A validator on one key still cannot read the other keys.

The order of the output and the errors does not depend on the hash seed either.
In voluptuous 0.16.0, the order of "required key not provided" errors, and the
key order of a mapping filled with defaults, change with `PYTHONHASHSEED`: with
five missing required keys, seed 1 reports `charlie` first and seed 2 reports
`echo` first. That was [issue #484](https://github.com/alecthomas/voluptuous/issues/484),
fixed on the upstream main branch in
[PR #545](https://github.com/alecthomas/voluptuous/pull/545) but not in a
release yet. In Probatio the order is the same on every run: errors and plain
`Required`/`Optional` defaults follow the schema's declaration order (an
`Exclusive` group's default is filled after them):

```python
from probatio import MultipleInvalid, Optional, Required, Schema

schema = Schema(
    {Required("alpha"): int, Required("bravo"): int, Required("charlie"): int}
)

try:
    schema({})
except MultipleInvalid as err:
    print([error.path for error in err.errors])  # [['alpha'], ['bravo'], ['charlie']]

Schema({Optional("bravo", default=1): int, Optional("alpha", default=2): int})({})
# {'bravo': 1, 'alpha': 2}
```

## How compatibility is checked

The drop-in claim is tested, not asserted. voluptuous 0.16.0 is pinned as a
dev-only oracle in Probatio's development dependencies (no code is copied from
it), and three layers of evidence back the claim:

- **voluptuous's own test suite runs against Probatio.** Through the shim,
  upstream `tests.py` at 0.16.0 imports Probatio instead of voluptuous. Of its
  167 tests, 115 pass. The other 52 are known divergences, each marked as a
  strict expected failure with its reason in `compat/voluptuous/conftest.py`: 25
  assert voluptuous's rendered error string (ADR-015), 26 hit another documented
  deviation such as a reworded message, and one tests a voluptuous internal. A
  failure in one of the 115 fails the run, and strict means a marked test that
  starts to pass fails it too. A new difference inside a test that is already marked would not
  show here; the differential tests below are for that. This is voluptuous's own
  authors' notion of the contract, checked.
- **Differential tests in Probatio's suite** (`tests/test_conformance.py`,
  `tests/test_fidelity.py`, `tests/test_v0_16.py`). The same schemas and inputs
  run through both libraries and the results are compared: the same accepted or
  normalized value, the same error paths, and the same bare error messages
  where downstream code string-matches them. A divergence is treated as a
  Probatio bug unless it is one of the documented deviations above.
- **Home Assistant's `config_validation` test suite passes** with voluptuous
  swapped out for Probatio through the shim. That suite exercises voluptuous
  hard across a large, real configuration surface, so it is a strong signal
  that the drop-in promise holds in practice.

## Where to next

- [Migrating from voluptuous](/getting-started/migrating-from-voluptuous/): the
  step-by-step swap.
- [API reference](/reference/): the full public surface.
