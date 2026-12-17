---
title: Life of a validation
description: One schema traced from construction through interpreted calls, code generation, and a failing call, with the code that runs at each step.
---

The [architecture](/project/architecture/) page is the map. This page is the
walk. It follows one schema from the line that builds it to the error it raises,
and names the file and function at every step, so you can read along in the
source. Everything shown here was run against the code; where a private
attribute shows up, it is there to look inside, not to build on.

The schema:

```python
from probatio import All, Coerce, Range, Schema

schema = Schema({"port": All(Coerce(int), Range(1, 65535))})
```

## Construction

Python evaluates the arguments first, so the validators exist before the
`Schema` does.

`Coerce(int)` and `Range(1, 65535)` just store their settings. `All.__init__`
(`validators/combinators.py`) compiles its branches right away, in
`_compile_branches`. Each branch goes through `compile_schema` in `schema.py`,
which sees a leaf (not a container or a `Schema`) and hands it straight to
`compile_node` in `_compile.py`. Both validators subclass `_SafeValidator`
(`validators/_base.py`) and carry `__probatio_safe__`, so `compile_node` returns
them as they are, with no `ValueError` guard around them. A two-validator `All`
also stores the pair for the unrolled fast path in `All.__call__`.

Then `Schema.__init__` runs. It reads the build policy (`_build_policy.py`). The
default is `EAGER`, so it builds now; under `LAZY`, a plain top-level schema
would park `_not_built` in `_compiled` and build on its first call instead.

`Schema._build` sets up a `CompileCtx` (the extra-key policy, `PREVENT_EXTRA`,
and `required=False`) and calls `compile_node` on the dict:

- `_compile_dict` turns each item into a `_Candidate` through `_make_candidate`.
- `"port"` is a bare key, so it takes the schema-wide `required`, which is
  `False`. The key is optional, like voluptuous.
- The key is an exact `str`, so it is a literal. Its key check is the shared
  stand-in `_literal_key_is_looked_up`: the engine finds literal keys by dict
  lookup and never calls it.
- The value goes through `compile_node` once more. `All` is callable and safe,
  so the compiled value check is the `All` instance itself. On the way,
  `compile_node` sees that `All` has `validators` and asks `_schema_uses_self`
  whether a `Self` hides inside. It does not.
- The candidate keeps the raw `All` as `value_schema`, for the code generator.
  A list value would be kept as a copy taken now, and `All` keeps its own copy
  of its branches, so a caller changing either later cannot make the generated
  code check something the engine does not.

The candidates go into a `_MappingValidator` (`_engine.py`). Its constructor
indexes the literal keys for lookup and works out what it needs to track. This
schema has no required keys and no defaults, so there is nothing to finalize and
the engine will not even track which keys it saw.

Last, `Schema._arm_compile`. `_should_compile` finds no per-schema flag and a
policy that is not `OFF`, and `_compilable` finds a mapping with no `Self`. So
the schema arms: the engine moves to `_interpreted`, and `_compiled` becomes
the `_bootstrap` method. No code is generated, and the compile policy is not
final yet: `_bootstrap` reads it again on the first call.

```python
schema._compiled.__name__  # '_bootstrap'
type(schema._interpreted).__name__  # '_MappingValidator'
```

The state machine these moves belong to is drawn at the top of `schema.py`.

## Call 1: interpreted, and counting

```python
schema({"port": "8080"})  # {'port': 8080}
```

`Schema.__call__` checks `_built` (true), sees no `context` argument and no
`Self`, and calls `self._compiled(data)`. That is `_bootstrap`.

`_bootstrap` takes `_BOOTSTRAP_LOCK`, reads the policy (`AUTO`, no flag), and
installs `_auto_counter(interpreted)` through `_install_validator`. Then it
calls the new validator. So call 1 is already counted.

```python
schema._compiled.__qualname__  # 'Schema._auto_counter.<locals>.validate'
```

The counter bumps `calls` and runs the interpreted engine.
`_MappingValidator.__call__` checks the input is a mapping, walks
`data.items()`, finds `"port"` in its literal index, and calls the `All`
instance. `All` runs the stored pair: `Range(Coerce(int)("8080"))`, which is
`8080`. No errors collected, so it returns `{'port': 8080}`.

Calls 2 to 49 take the same road. The counter is a plain integer in a closure,
with no lock: a lock per call would cost more than compiling saves.

## Call 50: the schema is hot

The threshold is `_AUTO_COMPILE_THRESHOLD` in `schema.py`, and it is 50. The
comment above it explains the number: generating the first schema of a shape
costs far more than one call saves, and same-shape schemas reuse the cached code.

```python
for _ in range(48):
    schema({"port": "8080"})

schema._compiled.__qualname__  # 'Schema._auto_counter.<locals>.validate'
```

That was call 49. On call 50 the counter reaches the threshold before it
validates. It calls `Schema._compile_from`, which hands the engine to
`compile_mapping` in `_codegen.py`:

- `_is_generatable` checks the shape: string literal keys only (a `StrEnum`
  member counts), no aliases, no `Forbidden`, no `Exclusive` group with a default,
  and nothing that reaches a recursive `$ref`. This one passes.
- `_emit_field` writes the lines for `"port"`. The key is optional, so it reads
  with `data.get`. The value is an `All`, so `_inline_value` dispatches through
  the `_emitters` table to `_inline_all`, which inlines `Coerce(int)` with
  `_inline_coerce` and `Range` with `_inline_range`. Because the `Coerce` just
  pinned the value to an `int`, `_inline_all` drops the type guard `Range` would
  otherwise need.
- `_emit_extra` adds the `PREVENT_EXTRA` check, a superset test on the keys.
- `define_function` compiles the source (cached by text in `_compile_source`,
  under a name like `<probatio-generated-1>`) and runs it in its namespace.

`_install_validator` swaps the generated function into `_compiled`, and call 50
is the first call it validates.

```python
schema({"port": "8080"})  # {'port': 8080}
schema._compiled.__code__.co_filename  # '<probatio-generated-...>'
```

To see the source, run in development mode (`python -X dev`), which registers
generated code with `linecache`:

<!-- verify: skip -->

```python
import inspect

print(inspect.getsource(schema._compiled))
```

This is what it prints:

<!-- verify: skip -->

```python
def _validate(data):
    if type(data) is not dict:
        _cls = type(data)
        if id(_cls) not in _plain_ids and not _is_plain_dict_subclass(_cls):
            return _interpreted(data)
        out = _cls()
        _dict_update(out, data)
    else:
        out = dict(data)
    try:
        _v = data.get("port", _MISSING)
        if _v is _MISSING:
            pass
        else:
            if type(_v) is int:
                pass
            elif type(_v) is str:
                try:
                    _v = int(_v)
                except ValueError:
                    raise _Bail
            else:
                raise _Bail
            if not (_v >= 1):
                raise _Bail
            if not (_v <= 65535):
                raise _Bail
            out["port"] = _v
        if not _issuperset(data.keys()):
            raise _Bail
    except _Bail:
        pass
    else:
        return out
    return _interpreted(data)
```

Read it as a success path and nothing more. Anything it is not sure about raises
`_Bail`, and the whole input goes to `_interpreted`: the same `_MappingValidator`
that ran calls 1 to 49. That call sits after the `try`, not in the handler, so an
error it raises does not carry `_Bail` as its context. The generated code never
builds an error.

The block before the `try` picks the input type. A plain dict, nearly every call,
passes the one identity test. A dict subclass that overrides none of the dict
methods either side calls (a YAML loader's mapping class, say) is served too:
`out` becomes an empty instance of that class, built before validation the way
the engine builds it, so the result keeps the input's type. A subclass that does
override one (its constructor counts), a non-dict `Mapping`, and a non-mapping
all skip the attempt and go to `_interpreted` directly.

That includes valid input it does not handle. `Coerce(int)` takes a float, but
the inlined version only knows `int` and `str`, so a float bails and the engine
converts it:

```python
schema({"port": 80.0})  # {'port': 80}
```

## A failing call

```python
from probatio import MultipleInvalid

try:
    schema({"port": "x"})
except MultipleInvalid as caught:
    error = caught

str(error)  # "expected int at 'port'"
error.errors  # [CoerceInvalid('expected int')]
```

In the generated code, `int("x")` raises `ValueError`, which becomes `_Bail`,
and `_validate` returns `_interpreted(data)`. From there it is the interpreted
engine, step by step:

1. `_MappingValidator.__call__` finds `"port"` and calls the `All`.
2. `Coerce.__call__` (`validators/coerce.py`) catches the `ValueError` from
   `int("x")` and raises `CoerceInvalid` with the translation key
   `expected_type` and the placeholder `{'expected': 'int'}`. Its path is empty:
   a validator does not know where its value lives.
3. `All.__call__` catches the `Invalid`. It has no custom `msg`, so it wraps the
   error in a `MultipleInvalid`.
4. Back in the engine, `_collect` unwraps that collection. Each leaf error with
   an empty path is tagged with `error_type` `"dictionary value"` (kept for
   voluptuous), then `prepend(["port"])` puts the key on the front of its path.
5. After the loop, the engine raises `MultipleInvalid` with the collected
   errors. It propagates out of `_validate` and up to `Schema.__call__`, which
   re-raises a `MultipleInvalid` as it is. (A bare `Invalid` from a non-mapping
   schema would be wrapped here.)

The message is rendered when it is read, from the catalog in `_messages.py`.
`str()` of a `MultipleInvalid` is its first error, and `Invalid.__str__` adds the
path through `render_path` (`error.py`).

```python
error.errors[0].path  # ['port']
error.errors[0].error_type  # 'dictionary value'
error.errors[0].translation_key  # 'expected_type'
```

An out-of-range port takes the same route with a different leaf. The generated
code passes `type(_v) is int`, fails `_v <= 65535`, and bails. The engine runs
`Coerce(int)` again (`70000` stays `70000`), and `Range.__call__`
(`validators/comparison.py`) raises `RangeInvalid` with the key `range_max`:

```python
try:
    schema({"port": 70000})
except MultipleInvalid as caught:
    error = caught

str(error)  # "value must be at most 65535 at 'port'"
error.errors[0].placeholders  # {'max': 65535}
```

## The seam: a bail runs things twice

Every bail re-runs the whole mapping through the engine, so whatever the fast
path already ran, runs again. In the walk above that is invisible: the inlined
`Coerce` and `Range` are a few comparisons and an `int()`, and doing them twice
changes nothing.

A validator the generator cannot inline is different. It is called from the
generated code as an opaque function, and if a later field bails, the engine
calls it a second time:

```python
calls = []


def check_port(value):
    calls.append(value)
    return value


counted = Schema({"port": check_port, "host": str}).compile()

try:
    counted({"port": 8080, "host": 5})
except MultipleInvalid:
    pass

calls  # [8080, 8080]
```

For a pure validator the value and the error are the same either way; only the
number of calls differs, and only when the fast path bails. A `default` factory
has the same seam. A validator that keeps state can see more than an extra call:
if `check_port` returned `len(calls)`, the bail would make it return `2` where
an interpreted schema returns `1`.

The order differs too, bail or no bail. The generated code reads the fields in
schema order, and the engine walks the input in its own order. With
`{"host": "a", "port": 8080}`, a compiled schema calls the `port` validator
first, an interpreted one the `host` validator.

Probatio's own validators are pure, so neither shows for them. A user validator
that counts, logs, or writes somewhere sees both. The `_codegen` module
docstring and the 2026-12-02 amendment to
[ADR-011](https://github.com/frenck/probatio/blob/main/adr/011-opt-in-compiled-schema.md)
spell this out, together with the failure cost of nested compiled schemas.

## Where to go from here

- `tests/test_codegen.py` covers the generator, and
  `tests/test_codegen_source.py` the source registration used above.
  `just test-compiled` runs the whole behavioral suite with compilation forced
  on, and `just test-lazy-auto` runs it the way an application does: lazy
  builds, with the `AUTO` threshold lowered.
- Adding a validator? The checklist lives in
  [CONTRIBUTING.md](https://github.com/frenck/probatio/blob/main/.github/CONTRIBUTING.md#adding-a-validator).
