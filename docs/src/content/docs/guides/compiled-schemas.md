---
title: Compiled schemas
description: How Probatio compiles a hot schema into a specialized validator, on its own by default, and how to control or turn it off.
---

Probatio validates with one interpreted engine. On top of that, it can compile a
schema into a specialized validator: a flat function generated for that exact
schema, with the common per-key work unrolled and the common validators inlined.
It is faster, and it is the same result: on a representative config schema,
compiling takes a validation from roughly 2 µs to under 1 µs, about seven times
faster than the same schema in voluptuous (see [Numbers](#numbers)). With pure
validators and default factories, compiling only changes speed, never what a schema accepts, rejects, or
how it reports an error. One with side effects can see the difference:
the "Keep validators pure" caution under
[What compiles](#what-compiles-and-what-does-not) and
[the seam](/project/life-of-a-validation/#the-seam-a-bail-runs-things-twice)
explain how.

By default this happens on its own. You do not have to do anything to get it, and in
most cases you should not have to think about it at all. This page explains what it
does, how to steer it when you want to, and the one case where you should turn it
off.

## The default: it compiles itself

The process starts on the `AUTO` policy. Under `AUTO`, a schema validates
interpreted and quietly counts how often it is called. Once it has proven hot (it
has been validated enough times to be worth the cost), it compiles itself and runs
through the generated validator from then on. The line is currently drawn at
roughly 50 validations, an implementation detail that may move. A schema you build
and call once, or a handful of times, never crosses it, so it stays interpreted
and never pays for code generation.

There is no public way to ask whether a schema has compiled; the observable
effect is throughput, so measure that instead. [Performance](/reference/performance/)
shows how to benchmark it yourself.

So the practical rule is the same as it has always been: build a schema once, at
module scope, and reuse it. The hot ones speed themselves up.

```python
from probatio import Schema, All, Coerce, Range

# Built once, reused for every value. After enough calls it compiles itself.
PORT = Schema(All(Coerce(int), Range(min=1, max=65535)))

PORT("443")  # 443
PORT(8080)  # 8080
```

## Asking for it explicitly

When you know a schema is hot and you do not want to wait for the warmup, opt in per
schema. The `compile` flag and `Schema.compile()` both do that; `compile()` is
spelled to mirror `re.compile`, and unlike the flag it generates right away rather
than on first use.

```python
from probatio import Schema, Required, Optional

# Opt in at construction (generated on first validation).
schema = Schema({Required("name"): str, Optional("age"): int}, compile=True)

# Or opt in eagerly, generating now. Returns the same schema.
schema = Schema({Required("name"): str, Optional("age"): int}).compile()
```

`DataclassSchema` and `TypedDictSchema` take the same flag, and they are the
clearest win: compiling fuses field validation and object construction into one
function with no intermediate dict.

A nested dataclass compiles along with the dataclass that holds it when the field
is the dataclass itself (`Inner`), an optional one (`Inner | None`), or a list of
them (`list[Inner]`). A tree of dataclasses built from those (an API response,
say) runs generated from top to bottom. A nested dataclass reached any other way
stays interpreted: a union member (`Inner | Other`), a dict value
(`dict[str, Inner]`), a tuple element, an optional list (`list[Inner] | None`),
or a reference back to a dataclass that holds it (a recursive dataclass). The
flag of the outer dataclass decides for its nested dataclasses: `compile=False`
keeps them interpreted too. A nested TypedDict, or any `Schema` you use as a value,
compiles along with the schema that holds it in the same places: as the value
itself, an optional one, or a list of them. A schema that stays interpreted runs
a nested schema it holds as a value, or in a list, interpreted too, even one that
compiled on its own. That keeps a failure deep in a tree from costing twice as much
for every level above it.

```python
from dataclasses import dataclass
from probatio import DataclassSchema


@dataclass
class Point:
    x: int
    y: int


POINT = DataclassSchema(Point).compile()
POINT({"x": 1, "y": 2})  # Point(x=1, y=2)
```

To opt a schema out, pass `compile=False`. It then stays interpreted whatever the
process policy is, and so does its use as a value inside a schema that compiles.

## The process-wide policy

The default for any schema that does not set its own flag is the process policy.
Set it once, early, from deliberate startup code. There is no environment variable
on purpose: this is an architectural choice, not a deployment toggle that flips
behavior invisibly.

```python
from probatio import CompilePolicy, set_compile_policy

set_compile_policy(CompilePolicy.OFF)  # never compile unless a schema opts in
set_compile_policy(CompilePolicy.ON)  # compile every eligible schema on first use
set_compile_policy(CompilePolicy.AUTO)  # the default: compile a schema once it is hot
```

A per-schema `compile` flag always wins over the policy, in either direction. The
order of precedence is: `schema.compile()`, then the `compile=True`/`compile=False`
flag, then the process policy.

:::caution[Applications set this, not libraries]
`set_compile_policy` is a single process-wide switch, so only an application (the
process that owns the run) should call it. A library that sets it changes compilation
for every schema in the process, the application's own and those of unrelated
dependencies included, which is not a library's call to make. A library that wants a
particular schema compiled (or kept interpreted) sets the per-schema flag instead,
`Schema(..., compile=True)` or `compile=False`, and even then sparingly: whether
compilation pays depends on how the application drives the schema, so the `AUTO`
default is usually the right answer.
:::

## What compiles, and what does not

The generator handles the common shapes: dict (mapping) schemas, dataclasses, and
TypedDicts, including nested mappings, and single-element list schemas (`[str]`,
`[All(Coerce(int), Range(...))]`) both inside a mapping and at the top level. It
inlines the validators that show up most: `Coerce` to `int`/`float`, numeric
`Range`, plain `In` membership, type checks, an `Any` of literal choices
(`Any("on", "off")`, validated as a membership test), `Maybe(X)` (an optional
validated value), and `All`/`Any` chains of those. A subclass of one of these that
overrides `__call__` is not inlined: its override always runs, compiled or not.

Keys are string literals, plain `str` or a `StrEnum` member. In a plain mapping
schema, a literal `Remove` key, an `Inclusive` group, and an `Exclusive` group
without a default compile too, so a Home Assistant entity service schema
(`Remove("metadata")`, `StrEnum` field names, a brightness group) runs generated.
A dataclass compiles with plain `str` keys only.

Anything it does not handle is simply left interpreted. A recursive schema (`Self`,
a recursive JSON Schema `$ref`, or the part of a dataclass or TypedDict reached
through a reference back to itself), an `Exclusive` group with a default, a
`Remove` that is also required, defaulted, grouped, or matches by type, a
dataclass with a `Remove`, a group, or a `StrEnum` key, a `str` subclass key with
its own equality or hash, a multi-element list (an "each item matches one of
these" union), a list whose element does not inline, an exotic key (a type, a
validator, an `Alias`, `Forbidden`), a mapping whose `extra` is a callable
that decides per key: the schema works exactly as before, just
without the speedup. You never lose
correctness by compiling; at worst you do not gain speed.

This is the heart of the design. The generated function is a fast **success path
only**. The moment anything is off (a missing required key, a type mismatch, a
validator that raises, an unexpected key) it hands the value back to the interpreted
engine, which produces every error, path, code, and ordering. So there is one set of
validation semantics, not two, and the compiled path differs only by speed (with one
caveat for side-effecting validators, noted below).

:::note
Because failures run through the interpreted engine, an error-heavy workload sees
interpreted speed, not compiled speed. Compilation accelerates the happy path, which
is the one that runs in a steady system.
:::

:::caution[Keep validators pure]
The fast path runs fields optimistically. When it hands the value back to the
interpreted engine, a validator or a `default` factory that already ran before that
point runs a second time in the interpreted re-run. That happens on every failing
validation, and on the few valid inputs the generated code does not settle itself,
like a float for `Coerce(int)`, anywhere in the schema, nested mappings included. With
pure validators and default factories the returned value and the raised error are always identical; only
the number of calls differs. So a validator or default factory that mutates state (a counter, a
log line, an external call) can fire more than once for a single validation. The
order differs too: generated code calls the validators in schema order, the
interpreted engine in input order. Keep them
pure, which is the right shape for a validator regardless of compilation.
:::

:::note[Settings are read once]
Generated code bakes in the settings of the validators it inlines (`Coerce`,
`Range`, `Length`, `Match`, `In`) as they are when the code is generated.
Reassigning one of those later, like `Coerce.type` or a `Range` bound, is seen
by the regular engine, but a schema that already compiled keeps accepting what
the old settings accepted. Only the values the generated code hands back to the
regular engine (a failure, or a case it defers) see the new settings, so the
result depends on which path a value takes. Treat a validator as fixed once it
is in a schema; to change one, build a new schema. See the
[compatibility matrix](/reference/compatibility-matrix/#intentional-deviations).
:::

## The one time to turn it off

Each compiled schema holds a generated code object and a small namespace capturing
its validators. For a fixed set of schemas (the normal case, even a large one built
once at import) that is bounded and cheap, and schemas of the same shape share a
single code object behind the scenes.

The exception is a workload that builds an unbounded stream of **unique** schemas,
a new distinct schema per request that is never reused. There, compiling each one
grows memory without bound. `AUTO` already protects you (a one-shot schema never
crosses the warmup threshold, so it is never compiled), but if you run such a
workload under `ON`, turn it off:

```python
from probatio import CompilePolicy, set_compile_policy

set_compile_policy(CompilePolicy.OFF)
```

If your schemas are a fixed set built once, which is almost always the case, you do
not need to think about this.

## Numbers

On the bundled benchmarks, compiled validation runs up to roughly seven times faster
than the same schema in voluptuous, and the interpreted engine already runs about
one and a half to three and a half times faster. The exact ratio moves with the
machine, the Python version, and the schema. See [Performance](/reference/performance/)
for the cost model, the honest caveats, and how to measure it yourself.
