---
title: Dict schemas and markers
description: Required and optional keys, defaults, extra-key policy, and key groups.
---

A `dict` schema validates a mapping: each key in the schema describes a key that
may appear in the data, and its value is the schema for that key's value. Markers
are special keys that carry intent, such as "this key is required" or "fill this
in when it is absent."

## Required and optional keys

By default a literal key is allowed but not required, and an unknown key is
rejected. `Required` and `Optional` make the intent explicit:

```python
from probatio import Schema, Required, Optional

schema = Schema(
    {
        Required("name"): str,
        Optional("nickname"): str,
    }
)

schema({"name": "Frenck"})  # {'name': 'Frenck'}
```

Leaving out a required key fails:

```python
from probatio import Schema, Required, Invalid

schema = Schema({Required("name"): str})

try:
    schema({})
except Invalid as err:
    print(err)  # required key not provided at 'name'
```

A marker compares and hashes by its key, so `Required("name")` and `"name"` are
the same dict key. You annotate a key without changing how it is matched.

## Defaults

`Optional` (and `Required`) take a `default`. When the key is absent, the default
fills it in. A callable default is called each time, which is how you get a fresh
list or dict per validation rather than a shared one:

```python
from probatio import Schema, Optional

schema = Schema(
    {
        Optional("port", default=8080): int,
        Optional("tags", default=list): [str],
    }
)

schema({})  # {'port': 8080, 'tags': []}
```

A callable default may return `UNDEFINED` to decline: the key is then left absent,
exactly as if it had no default. This is useful for a default that depends on
runtime context (the active platform, which plugins are loaded), where sometimes
no value should be supplied:

```python
from probatio import Schema, Optional, UNDEFINED

context = {"fast": True}


def speed_default():
    return 80 if context["fast"] else UNDEFINED


schema = Schema({Optional("speed", default=speed_default): int})

print(schema({}))  # {'speed': 80}
context["fast"] = False
print(schema({}))  # {}
```

For a `Required` key a declining default leaves the key missing, so it is reported
as a missing required key.

## The extra-key policy

What happens to a key the schema does not mention is controlled by the `extra`
argument to `Schema`. By default unknown keys are rejected:

```python
from probatio import Schema, Invalid

schema = Schema({"name": str})

try:
    schema({"name": "app", "debug": True})
except Invalid as err:
    print(err)  # not a valid option at 'debug'
```

When a rejected key looks like a misspelling of one the schema knows, the error
points at the closest matches and carries them on the error as
`ExtraKeysInvalid.candidates`, so a tool can show "did you mean ...?" without
recomputing it:

```python
from probatio import Schema, Invalid

schema = Schema({"name": str, "email": str})

try:
    schema({"nmae": "app"})
except Invalid as err:
    error = err.errors[0]
    print(error)  # not a valid option, did you mean 'name'? at 'nmae'
    print(error.candidates)  # ['name']
```

The bar is a real misspelling, not a family resemblance. Two keys that share a
prefix and differ after it (`device_class` against `device_info`) are different
fields, not a typo of one another, so no suggestion is offered: a hint pointing at
the wrong field costs more than no hint at all.

The match runs on data you did not write, so it is bounded. A key longer than 200
characters gets no suggestion (no real key is that long), and neither does any
error past the first 20 that could carry one in a single validation: a payload
with ten thousand unknown keys gets the same errors, without paying for ten
thousand matches. An `In` with more than 1,000 options suggests nothing either; its
message already lists them. Past a limit the error is otherwise unchanged:
`candidates` is empty, as when nothing was close. A `SomeOf` joins the messages of
its failed branches while it validates, so those carry no suggestion at all.

The three policies are `PREVENT_EXTRA` (the default), `ALLOW_EXTRA` (keep unknown
keys untouched), and `REMOVE_EXTRA` (drop them from the result):

```python
from probatio import Schema, ALLOW_EXTRA, REMOVE_EXTRA

Schema({"name": str}, extra=ALLOW_EXTRA)(
    {"name": "app", "x": 1}
)  # {'name': 'app', 'x': 1}
Schema({"name": str}, extra=REMOVE_EXTRA)({"name": "app", "x": 1})  # {'name': 'app'}
```

### Deciding per key

When the answer depends on the key, pass a callable as `extra`. It is called
once for each key no schema key took, with that key as its only argument, and
returns the policy for that one key: `ALLOW_EXTRA` keeps it, `REMOVE_EXTRA`
drops it, and `PREVENT_EXTRA` rejects it with exactly the error (and the "did
you mean" suggestion) the constant gives.

ESPHome stamps an `id` on component configs that most component schemas have no
use for. Dropping that one key while keeping everything else strict is a
one-liner:

```python
from probatio import PREVENT_EXTRA, REMOVE_EXTRA, Invalid, Schema


def drop_id(key):
    return REMOVE_EXTRA if key == "id" else PREVENT_EXTRA


schema = Schema({"name": str, "port": int}, extra=drop_id)

schema({"name": "app", "port": 80, "id": "node"})  # {'name': 'app', 'port': 80}

try:
    schema({"name": "app", "prot": 80})
except Invalid as err:
    print(err)  # not a valid option, did you mean 'port'? at 'prot'
```

The callable can mix all three in one payload. Here vendor `x-` keys are kept,
private `_` keys are dropped, and anything else is rejected:

```python
from probatio import ALLOW_EXTRA, PREVENT_EXTRA, REMOVE_EXTRA, Schema


def vendor_keys(key):
    if key.startswith("x-"):
        return ALLOW_EXTRA
    if key.startswith("_"):
        return REMOVE_EXTRA
    return PREVENT_EXTRA


schema = Schema({"name": str}, extra=vendor_keys)

schema(
    {"name": "app", "x-trace": "on", "_cache": 1}
)  # {'name': 'app', 'x-trace': 'on'}
```

To reject a key with a message of your own, raise `Invalid` from the callable.
The error is reported at that key's path and collected with the other errors,
like any key error:

```python
from probatio import PREVENT_EXTRA, Invalid, Schema


def renamed(key):
    if key == "host":
        raise Invalid("renamed to 'address'")
    return PREVENT_EXTRA


schema = Schema({"address": str}, extra=renamed)

try:
    schema({"host": "example.com"})
except Invalid as err:
    print(err)  # renamed to 'address' at 'host'
```

A few things to know:

- A key the schema matches never reaches the callable, so a payload without
  unknown keys costs nothing extra.
- The callable travels into nested mappings exactly as the constants do: mapping
  values, lists of mappings, `Maybe` and combinator branches. A nested `Schema`
  with its own `extra` keeps its own.
- The answer must be one of the three constants, or an int equal to one, so
  `True` and `False` work as `ALLOW_EXTRA` and `PREVENT_EXTRA`. Anything else,
  like a `None` from a callable that forgot to return, raises `SchemaError`
  naming the key and the value: it is a bug in the callable, not in the data.
- `schema.extra` holds the callable, and `extend()` keeps it unless you pass an
  `extra` of your own. A schema with a callable policy pickles when the callable
  does (a module-level function, not a lambda).
- A [compiled schema](/guides/compiled-schemas/) leaves a mapping with a callable
  policy on the interpreted engine, since the answer is only known at run time.
- `to_json_schema` and `to_openapi` render such a mapping open, like
  `ALLOW_EXTRA`. That is wider than the schema wherever the callable would reject
  a key, so `strict=True` refuses it.
- This is a Probatio extension. voluptuous takes only the constants (it raises
  `TypeError` for a callable), so no working voluptuous code changes meaning.

For finer control than a whole-schema policy, `Extra` is a catch-all key:
`{Extra: validator}` validates every otherwise-unmatched key against `validator`.
Use `{Extra: object}` to allow anything.

```python
from probatio import Schema, Extra

schema = Schema({"name": str, Extra: int})

schema({"name": "app", "a": 1, "b": 2})  # {'name': 'app', 'a': 1, 'b': 2}
```

## Removing keys

`Remove` drops matching keys from the output. The value is still validated; only
a value that validates is dropped, so `Remove` does not hide a type error.

```python
from probatio import Schema, Remove

schema = Schema({"keep": int, Remove("drop"): str})

schema({"keep": 1, "drop": "gone"})  # {'keep': 1}
```

## Forbidding keys

`Forbidden` is the inverse of `Required`: the key must _not_ be present. If it
appears, validation fails with "key not allowed". The mapped value is never
looked at, so the idiom is to map it to `object`.

```python
from probatio import Schema, Required, Forbidden

schema = Schema({Required("id"): int, Forbidden("password"): object})

schema({"id": 1})  # {'id': 1}
```

A present forbidden key fails:

<!-- verify: raises MultipleInvalid -->

```python
from probatio import Schema, Forbidden

schema = Schema({Forbidden("password"): object})

schema({"password": "secret"})  # key not allowed at 'password'
```

It composes with `extend`, so a base schema can be tightened to forbid a key it
used to allow.

## Aliasing keys

`Alias` accepts a value under more than one name and stores it under a single
canonical name. It is the answer when a source spells a key differently from your
target: a kebab-case config key for a snake_case field, or a reserved word like
`class`. The first argument is the canonical name (used in the output), and the
rest are aliases accepted in the input.

```python
from probatio import Schema, Alias

schema = Schema({Alias("user_name", "user-name", "userName"): str})

schema({"user-name": "ada"})  # {'user_name': 'ada'}
schema({"userName": "ada"})  # {'user_name': 'ada'}
schema({"user_name": "ada"})  # {'user_name': 'ada'}
```

The canonical name is accepted as an input name too, and leads the search, so it
wins when it and an alias both appear. Among aliases, the first one in the order
you listed wins. Pass `accept_canonical=False` for a strict rename that accepts
only the aliases:

```python
from probatio import Schema, Alias

schema = Schema({Alias("name", "alias", accept_canonical=False): str})

schema({"alias": "ada"})  # {'name': 'ada'}
schema({"name": "ada"})  # {} (the canonical name is not an input name here)
```

Note what the second call does: the canonical key is still recognized, so it is
not reported as an unknown key, but its value is dropped from the output. An
actually unknown key would raise.

An aliased key is optional by default (its `default` applies when absent under
every name); pass `required=True` to demand one of its names. An alias that names
another key in the schema, or that two keys share, is rejected at build time, so
an ambiguous schema fails fast rather than at validation. So is a name that is not
a literal: a type or a validator (`Alias(Any("a", "b"), "x")`) has no single
spelling to look up in the input or to emit under.

## Redacting secret values

`Secret` marks a key whose value is a credential, so a validation failure under it
is redacted: the error still reports the path and its `code`, but its message is
the generic `not a valid value`, and `humanize_error` shows `<redacted>` instead
of the offending value (see [error handling](/guides/error-handling/)). The
specific message is dropped too, because a validator's message can quote the
value. The value passes through validation unchanged; `Secret` marks the key, it
does not transform the value.

```python
from probatio import Schema, Required, Secret, MultipleInvalid
from probatio.humanize import humanize_error

schema = Schema({Required(Secret("password")): int})
data = {"password": "hunter2"}
try:
    schema(data)
except MultipleInvalid as err:
    print(humanize_error(data, err))
    # not a valid value at 'password'. Got <redacted>
```

Secrecy is an independent facet, so it composes with the presence markers by
nesting: `Optional(Secret("password"))` (equivalently `Secret(Optional("password"))`)
is an optional, redacted key. Order does not matter. The marker names a concrete
key, so `Secret(str)` (a type key) is refused at build time.

Redaction covers validation errors only, the output a schema controls, not values
you log yourself elsewhere. A missing required secret key keeps `required key not
provided` (or the marker's own `msg`), since neither quotes a value. An error on a
container that holds a secret key (a check across fields, say) keeps its own
message, and `humanize_error` prints that container with `<redacted>` for the
secret value. The `secret` flag rides on each error under a secret key
(`err.errors[0].secret`, and in `as_dict()`), so a consumer building its own output
from the input data can redact those values. An error on the container does not
carry the flag: a consumer printing that container has to mask the secret in it
itself.
The [security guide](/project/security/) covers the threat model.

## Type and callable keys

A key does not have to be a literal. A type key validates _every_ key of that
type, which is how you describe an open mapping like "string keys, integer
values":

```python
from probatio import Schema

schema = Schema({str: int})

schema({"a": 1, "b": 2})  # {'a': 1, 'b': 2}
```

A key that fails the type is reported against that key, the same way voluptuous
does:

```python
from probatio import Schema, Invalid

schema = Schema({str: int})

try:
    schema({1: 2})
except Invalid as err:
    print(err)  # expected str at '[1]'
```

## Co-dependent and exclusive keys

`Inclusive` ties keys into a group that must appear together, all or none.
`Exclusive` ties keys into a group where at most one may appear. Both take the
group name as their second argument.

```python
from probatio import Schema, Inclusive

schema = Schema(
    {
        Inclusive("lat", "coords"): float,
        Inclusive("lon", "coords"): float,
    }
)

schema({"lat": 52.1, "lon": 5.1})  # {'lat': 52.1, 'lon': 5.1}
```

Providing only part of an inclusive group fails, and the error points at the
group, not a single key:

```python
from probatio import Schema, Inclusive, Invalid

schema = Schema(
    {
        Inclusive("lat", "coords"): float,
        Inclusive("lon", "coords"): float,
    }
)

try:
    schema({"lat": 52.1})
except Invalid as err:
    print(
        err
    )  # some but not all values in the same group of inclusion 'coords' at '<coords>'
```

Since no single key is at fault, a group error reports a synthetic path segment
named after the group, in angle brackets: `<coords>` here, `<auth>` below.

An exclusive group is optional by default (none of its keys is fine). Two flags
change what an empty group does. `required=True` makes the group demand exactly
one key:

<!-- verify: raises MultipleInvalid -->

```python
from probatio import Schema, Exclusive

schema = Schema(
    {
        Exclusive("token", "auth", required=True): str,
        Exclusive("password", "auth", required=True): str,
    }
)

schema({})  # exactly one of ['token', 'password'] is required at '<auth>'
```

A `default` fills its member in when the group is empty (and wins over
`required`, since a default already satisfies the group):

```python
from probatio import Schema, Exclusive

schema = Schema(
    {
        Exclusive("mode", "m", default="auto"): str,
        Exclusive("custom", "m"): str,
    }
)

schema({})  # {'mode': 'auto'}
```

Both are group-level: set either on any member and it governs the whole group.

A group member does not have to be a literal name. The first argument is a key
schema like any other, so it can be an `Any` of names, a type, or any validator,
and the member counts as present when some key in the data matches it. That makes
`Any("hours", "minutes")` one member, satisfied by either name:

```python
from probatio import Any, Inclusive, Schema

schema = Schema(
    {
        Inclusive(Any("hours", "minutes"), "duration"): int,
        Inclusive("name", "duration"): str,
    }
)

schema({"hours": 1, "name": "tea"})  # {'hours': 1, 'name': 'tea'}
```

Both of the member's names may appear. They still count as the one member, so
they neither stand in for the rest of the group nor collide with each other in an
exclusive group:

```python
from probatio import Any, Inclusive, Schema

schema = Schema(
    {
        Inclusive(Any("hours", "minutes"), "duration"): int,
        Inclusive("name", "duration"): str,
    }
)

value = {"hours": 1, "minutes": 5, "name": "tea"}

schema(value)  # {'hours': 1, 'minutes': 5, 'name': 'tea'}
```

Either side alone still fails the group. voluptuous reads a member like this as
never present, which leaves the group impossible to satisfy; see the
[intentional deviations](/reference/compatibility-matrix/#intentional-deviations).

## Marking required across a whole schema

Instead of wrapping every key in `Required`, pass `required=True` to `Schema` to
make every key required by default; individual `Optional` keys still opt out.

```python
from probatio import Schema, Optional

schema = Schema({"a": int, Optional("b"): int}, required=True)

schema({"a": 1})  # {'a': 1}
```
