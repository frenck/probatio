---
title: Schemas from TypedDicts
description: Generate a validating schema straight from a TypedDict, with the field annotations driving the validators and the typed dict coming back out.
---

A `TypedDict` describes the shape of a plain dict: which keys it has and what
each value is typed as. `TypedDictSchema` reads that shape and builds a schema
from it, so you validate against the keys you already declared instead of writing
the schema twice.

The annotation engine is shared with [dataclasses](/guides/dataclasses/), but the
two are different tools for different jobs. A dataclass schema validates a mapping
and hands you back a constructed instance. A TypedDict is a plain dict at runtime,
so a TypedDict schema validates the mapping and returns it unchanged, just typed.
Dict in, dict out, at no construction cost.

## The basics

Pass a `TypedDict` type to `TypedDictSchema`. The validated mapping comes back as
is, and your type checker sees it as the `TypedDict`, so `result["port"]` is an
`int` to the type checker with nothing extra at runtime.

```python
from typing import TypedDict

from probatio import TypedDictSchema


class Config(TypedDict):
    port: int
    host: str


schema = TypedDictSchema(Config)
schema({"port": 8080, "host": "nas"})  # {'port': 8080, 'host': 'nas'}
```

By default every key is required, and a missing one is reported like any other
validation error:

<!-- verify: raises MultipleInvalid -->

```python
from typing import TypedDict

from probatio import TypedDictSchema


class Config(TypedDict):
    port: int
    host: str


TypedDictSchema(Config)({"port": 8080})  # required key not provided at 'host'
```

The keys are closed: an unknown key is rejected, the same as the default dict
schema. Pass `extra=ALLOW_EXTRA` (keyword-only) to keep unknown keys instead, or
declare them on the class itself (see
[Extra keys](#extra-keys-closed-and-extra_items)).

A `TypedDict` from `typing_extensions` works the same as one from `typing`, along
with its `Required`, `NotRequired`, and `ReadOnly`. Probatio does not depend on
`typing_extensions`; it recognizes its classes when your code uses them.

## Required and optional keys

A `TypedDict` carries its own notion of which keys are required, and the schema
honors it. A `total=False` class makes every key optional; `Required` and
`NotRequired` set it per key. An optional key that is absent is simply left out of
the result, no default is invented. Because requiredness comes from the
`TypedDict` itself, there is no `required` argument to override it, unlike
`DataclassSchema`.

```python
from typing import TypedDict, NotRequired

from probatio import TypedDictSchema


class Server(TypedDict):
    name: str
    port: NotRequired[int]


schema = TypedDictSchema(Server)
schema({"name": "nas", "port": 22})  # {'name': 'nas', 'port': 22}
schema({"name": "nas"})  # {'name': 'nas'}
```

A `total=False` class flips the default, so nothing is required:

```python
from typing import TypedDict

from probatio import TypedDictSchema


class Partial(TypedDict, total=False):
    a: int
    b: str


TypedDictSchema(Partial)({})  # {}
```

A `ReadOnly` key (PEP 705, from `typing` on Python 3.13 and later, or from
`typing_extensions`) only forbids mutation, so it validates as the type it wraps
and leaves presence alone. It combines with
`Required` and `NotRequired` in either order: `ReadOnly[NotRequired[int]]` and
`NotRequired[ReadOnly[int]]` are both an optional `int`.

## Annotations drive the validators

Each field's annotation becomes a validator. The mapping is deep, not just the
container type: a parameterized generic keeps its element types, a union with
`None` becomes `Maybe`, and a nested `TypedDict` (or dataclass) recurses into its
own schema. The full table is the same one
[dataclasses use](/guides/dataclasses/#annotations-drive-the-validators).

```python
from typing import TypedDict

from probatio import TypedDictSchema


class Config(TypedDict):
    port: int
    host: str


class Service(TypedDict):
    name: str
    config: Config


TypedDictSchema(Service)({"name": "web", "config": {"port": 80, "host": "nas"}})
# {'name': 'web', 'config': {'port': 80, 'host': 'nas'}}
```

A generic `TypedDict` used with its arguments, like `Page[int]` for
`class Page[T](TypedDict)`, validates its fields with the arguments filled in, the
same as a [generic dataclass](/guides/dataclasses/#generic-dataclasses-and-typeddicts).

Inheriting from a parameterized generic `TypedDict` (`class Child(Page[int])`, or
`class Child[U](Page[U])`) is not supported yet, and building a schema for such a
class raises a `SchemaError`. Python erases a `TypedDict`'s bases from its MRO, so
which class declares an inherited field, and which binding of `T` applies to it,
cannot be told reliably. Inheriting the generic class bare (`class
Child(Page)`) is allowed: `T` stays unbound there, so its bound applies. Under
`from __future__ import annotations` an inherited field over a `class Page[T]`
parameter cannot be resolved from the subclass at all, so that raises a
`SchemaError` too; the `Generic[T]` spelling does not have that problem.

For anything beyond the type check (a length, a range, a pattern), the same two
options as dataclasses apply: pass `additional_constraints`, a map from key to a
validator that runs after the type check, or put the rule on the field with
`Annotated`.

```python
from typing import TypedDict

from probatio import TypedDictSchema, Length


class Config(TypedDict):
    port: int
    host: str


schema = TypedDictSchema(Config, {"host": Length(min=2)})
schema({"port": 8080, "host": "nas"})  # {'port': 8080, 'host': 'nas'}
```

With `Annotated`, the rule lives on the field itself, next to the type:

```python
from typing import Annotated, TypedDict

from probatio import TypedDictSchema, Range


class Net(TypedDict):
    port: Annotated[int, Range(min=1, max=65535)]


TypedDictSchema(Net)({"port": 8080})  # {'port': 8080}
```

## Extra keys: closed and extra_items

PEP 728 lets a `TypedDict` say what may sit beyond its fields. Probatio reads it
from `typing_extensions` today, and from `typing` once it lands there:

- `closed=True` (or `extra_items=Never`): no other keys. That is the default
  anyway, so it changes nothing here.
- `extra_items=X`: any other key is allowed, and its value is validated as `X`,
  with errors reported at that key. A declared field still validates against its
  own type, never against `X`. `X` is read like a field annotation: a string
  (`extra_items="Node"`, even naming the class itself) resolves in the class's
  module, `extra_items=None` means every extra value must be None, and an `X`
  that comes down to `Never` (under `ReadOnly`, or as a type argument) closes the
  class.
- `closed=False`: any other key is allowed, as it is.

A class that declares nothing takes its base's declaration, as the PEP says.

```python
from typing_extensions import TypedDict

from probatio import TypedDictSchema


class Counters(TypedDict, extra_items=int):
    name: str


schema = TypedDictSchema(Counters)
schema({"name": "web", "hits": 3, "misses": 1})
# {'name': 'web', 'hits': 3, 'misses': 1}
```

<!-- verify: raises MultipleInvalid -->

```python
schema({"name": "web", "hits": "many"})
# MultipleInvalid: expected int at 'hits'
```

The declaration replaces the default policy, not one you choose. An `extra` you
pass to `TypedDictSchema` wins over the class: `extra=PREVENT_EXTRA` rejects the
extra keys even of an `extra_items` class, and `extra=ALLOW_EXTRA` keeps them
unchecked. The same holds for a nested `TypedDict`: an `extra` passed to the
enclosing schema, or a `Key(extra=...)` on the field, wins over its declaration,
while under the default the nested class keeps its own.

## The functional form

`create_typeddict_schema(typeddict_type, additional_constraints=None)` builds the
same schema without the class wrapper. It returns a plain `Schema`, so it does not
carry the `TypedDict` type for the type checker the way `TypedDictSchema` does.

```python
from typing import TypedDict

from probatio import create_typeddict_schema


class Config(TypedDict):
    port: int
    host: str


create_typeddict_schema(Config)({"port": 8080, "host": "nas"})
# {'port': 8080, 'host': 'nas'}
```

## What carries over from dataclasses

The two share the annotation engine, so the [dataclasses
guide](/guides/dataclasses/) covers the rest, and it all behaves the same with a
`TypedDict`:

- The [annotation mapping table](/guides/dataclasses/#annotations-drive-the-validators),
  including type aliases and `TypeVar`s, and the
  [annotations that are refused](/guides/dataclasses/#annotations-that-are-refused)
  when the schema is built.
- [Coercing a field's type](/guides/dataclasses/#coercing-a-fields-type) with an
  `Annotated` hint.
- [Recursive](/guides/dataclasses/#recursive-dataclasses) and mutually recursive
  types, with the same depth guard.
- [Discriminated unions](/guides/dataclasses/#discriminated-unions) over a shared
  literal tag.
- [Key facets on fields](/guides/dataclasses/#key-facets-on-fields): `Key(...)` in
  the `Annotated` metadata to redact, alias, group, forbid, or override the presence
  of a field.
- [Extra keys propagating into nested schemas](/guides/dataclasses/#extra-keys-all-the-way-down):
  `extra` applies at every level, including a nested `TypedDict`, and `Key(extra=...)`
  pins a different policy for one field's subtree.

The one difference is the result: a dataclass schema constructs an instance, a
TypedDict schema returns the validated dict. Because nothing is constructed, a
`TypedDict` also accepts `Key(forbidden=True)`/`Key(remove=True)` fields with no
default (they simply shape the validated dict), where a dataclass would need one.

## Speed

The [compiled engine](/guides/compiled-schemas/) applies here too:
`TypedDictSchema` takes the same `compile=True` flag and `.compile()` method,
and under the default policy a hot schema compiles itself. The trusted escape
hatch also carries over: `TypedDictSchema.construct(data)` skips validation and,
since nothing is constructed, returns the dict unchanged (see
[trusted construction](/guides/dataclasses/#trusted-construction-without-validation)).

```python
from typing import TypedDict

from probatio import TypedDictSchema


class Point(TypedDict):
    x: int
    y: int


POINT = TypedDictSchema(Point).compile()
POINT({"x": 1, "y": 2})  # {'x': 1, 'y': 2}
```

## Limits

The value is not coerced between container types: a list stays a list even where
the annotation says `tuple`.

A TypedDict class on its own is not a schema. A class in a schema means an
instance check, and Python allows no `isinstance` on a TypedDict, so
`Schema(Config)`, `[Config]`, or `Any(int, Config)` is refused with a `SchemaError`
when the schema is built. Wrap it instead: `TypedDictSchema(Config)` works anywhere
a schema does. Inside a parameterized annotation such as `list[Config]` the
TypedDict is read for its fields, so that needs no wrapping.
