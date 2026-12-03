---
title: JSON Schema
description: Render a Probatio schema as JSON Schema, build one back, and stay safe doing it.
---

A Probatio schema is Python data. JSON Schema is the lingua franca other tools
speak. The two codecs translate between them, for the constructs that map
cleanly. They are exported from the top level, so
`from probatio import to_json_schema, from_json_schema` is all you need.
That unlocks the places JSON Schema already lives: editor validation of config
files, form generation in a frontend, and LLM tool definitions (worked through
in the [LLM tool recipe](/recipes/llm-tools/)). Decoded input is treated as
untrusted by default; the
[guards](#untrusted-input-is-the-default-assumption) are covered at the bottom
of this page.

The same decoder backs OpenAPI (see [OpenAPI](/guides/openapi/)), and a third
codec renders the flat shape config frontends consume (see [Field
lists](/guides/field-lists/)).

## Both directions

`to_json_schema(schema)` renders a schema as a JSON Schema dictionary.
`from_json_schema(dict)` is the inverse: it builds a `Schema` back. Together they
round trip the parts that have a clean mapping.

```python
from probatio import Schema, Required, Optional, to_json_schema

schema = Schema({Required("name"): str, Optional("port", default=8080): int})
to_json_schema(schema)
# {'type': 'object', 'properties': {'name': {'type': 'string'}, 'port': {'type': 'integer', 'default': 8080}}, 'additionalProperties': False, 'required': ['name']}
```

Going the other way, a JSON Schema becomes a working validator. `required`
controls which keys must be present, `minimum` becomes a `Range`, and so on:

```python
from probatio import from_json_schema

document = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "age": {"type": "integer", "minimum": 0},
    },
    "required": ["name"],
}
schema = from_json_schema(document)
schema({"name": "Ada", "age": 37})  # {'name': 'Ada', 'age': 37}
```

A small round trip stays intact. Render a schema, build it back, validate:

```python
from probatio import Schema, Required, to_json_schema, from_json_schema

original = Schema({Required("name"): str, Required("age"): int})
rebuilt = from_json_schema(to_json_schema(original))
rebuilt({"name": "Ada", "age": 37})  # {'name': 'Ada', 'age': 37}
```

:::note
The mapping is not lossless. `to_json_schema` renders what JSON Schema can
express and turns a construct it cannot into an open schema (`{}`). Pass
`strict=True` to make that a `SchemaError` instead, so a lossy conversion is
caught rather than accepted silently. `from_json_schema` ignores purely
descriptive keywords but refuses a restrictive keyword it cannot honor (see
below). Treat a round trip as "the validatable shape survives", not "byte for
byte identical".
:::

## What the document describes

The document describes the values to send. For most schemas that is exactly what
the schema accepts. A validator that converts, or that takes a second spelling
of the same value, is the exception. There are four kinds:

- One that converts to a JSON type renders that type. `Coerce(int)` is an
  `integer` and `Boolean()` is a `boolean`. The schema also takes `"8080"` or
  `"yes"` and converts them; the document does not. `Clamp(0, 10)` renders its
  range: the schema also takes `15` and returns `10`.
- A container type renders as it was declared. `list[int]` is an array of
  integers and `dict[str, int]` an object of integers, though the schema runs
  `list(value)` and `dict(value)` and does not check the items. `Unique()` is an
  array of distinct items, though it takes any collection.
- One that parses into a Python object renders the form it reads. `FromEpoch()`
  returns a `datetime` and renders as a `number`, and `AsDatetime()` renders as a
  `date-time` string.
- One that takes a spelled-out form next to the plain one renders the plain one.
  `Percentage()` takes `75` and the string `"75%"`, returns either as it came, and
  renders as a `number` from 0 to 100.

```python
from probatio import All, Coerce, Range, Schema, to_json_schema

schema = Schema({"port": All(Coerce(int), Range(min=1, max=65535))})

schema({"port": "8080"})  # {'port': 8080}
to_json_schema(schema)["properties"]["port"]
# {'type': 'integer', 'minimum': 1, 'maximum': 65535}
```

The schema accepts the string `"8080"` and turns it into a number. The document
asks for the number, which is the form a producer should send: a form, a
generated client, an LLM filling in a tool call. So the document is not a filter
for raw input. A value the schema only accepts by converting it may not pass the
document.

The parts of an `All` are rendered together, as one description of one value.
They are not chained the way validation chains them, where each part gets what
the part before it returned. So a pipeline whose parts expect different forms,
like `All(str, Coerce(int))`, renders a document nothing satisfies. Where the
encoder knows a part changes the value in a way the later parts depend on (a
mapping that drops unknown keys, a subclass with its own `__call__`), it leaves
those later parts out and reports that as a widening.

`Range`, `Clamp`, `MultipleOf` and `Length` reject a value they cannot measure,
so their keywords travel with a type. On its own a `Range` is a `number`. A
bounded `Length` on its own is one branch per sized type (`string`, `array`,
`object`), with the bounds on that type's keyword: `Length` takes all three, and
`minLength` alone constrains only strings and lets `5` through. In an `All`
whose parts merge into one schema, a number bound takes the `type` a sibling
gives, and a `Length` takes a sibling's `string`, `array` or `object`; beside
any other type the length keeps its branches. Parts that conflict stay apart
under `allOf`, each typed on its own. An unbounded `Range()` or `Length()`
checks nothing and renders as `{}`.

```python
from probatio import All, Length, Range, Schema, to_json_schema

to_json_schema(Schema(Range(min=1)))
# {'type': 'number', 'minimum': 1}
to_json_schema(Schema(All(int, Range(min=1))))
# {'type': 'integer', 'minimum': 1}
to_json_schema(Schema(Length(min=1)))
# {'anyOf': [{'type': 'string', 'minLength': 1}, {'type': 'array', 'minItems': 1}, {'type': 'object', 'minProperties': 1}]}
to_json_schema(Schema(All(list, Length(min=1))))
# {'type': 'array', 'minItems': 1}
```

A `Match` pattern goes into the document as written, and a consumer reads it as
ECMA-262, the regex dialect of JSON Schema and OpenAPI. The two dialects differ
at the edges: Python's `$` also matches before a final line break, its `.` takes
a `\r`, and its `\d` and `\w` take any Unicode digit or letter where ECMA's take
ASCII. So `Match(r"^\d+$")` accepts `"12\n"` and `"١٢"`, and the document does
not. Neither is a value a producer means to send, so the pattern goes as written,
`strict=True` included. Where ECMA would read a pattern wider, the `pattern` is
left out and reported instead: ECMA's `\D` and `\W` (or a `[^\d]`) take
`"١٢"`, which Python's reject, and `\b` and `\B` differ both ways. Under `re.ASCII`, `\d`,
`\w` and `\b` read the same in both. The two dialects' whitespace differs too
(ECMA's has `U+FEFF` and lacks `\x1c` to `\x1f` and `U+0085`), so `\s` and `\S`
go as the list of what Python's `\s` matches, exactly. As with `True == 1`
below, a `not` or an exactly-one `SomeOf` would turn the narrowing into a
widening, so there the encoder falls back and reports it.

```python
from probatio import Match, Schema, to_json_schema

to_json_schema(Schema(Match(r"^\d+$")), strict=True)
# {'type': 'string', 'pattern': '^\\d+$'}
to_json_schema(Schema(Match(r"^\D+$")))
# {'type': 'string'}
```

## Widening the encoder, and overriding it

Those three kinds aside, `to_json_schema` is built not to reject what the schema
accepts. Where it cannot express a construct exactly it widens (an open `{}`, or
a looser keyword), so the emitted schema stays a superset of what Probatio
validates. One more place where the two part ways is equality: Python counts
`True` equal to `1`, so `Equal(1)` and `In([1, 2])` accept `True`, and JSON Schema
does not let `true` match `1`. The document asks for the `1`, which is what to
send. Where that narrowing would turn into a widening, the encoder covers it.
`NotIn([1])` rejects `true` too, so its `not` lists `true` beside `1` (a list or
an object member holding a boolean, `0` or `1` cannot list every mix, and is
reported). An exactly-one `SomeOf` over such a branch renders `anyOf`, since
`oneOf` would count one match where Python counts two, and reports it. `Unique()`
counts `1` and `true` as one item and refuses an array of lists, which
`uniqueItems` does not, so it is reported unless the parts before it in its `All`
check the items as one plain type (`str`, `int`, `bool` or `None`) and change
nothing, as in `All([str], Unique())`. `All([Lower], Unique())` is reported: its
items render as strings, but `"A"` and `"a"` are lowercased into duplicates
first. So is `[float]`, which turns integers into floats, and past 2\*\*53 two
integers JSON tells apart become one.

```python
from probatio import All, NotIn, Schema, Unique, to_json_schema

to_json_schema(Schema(NotIn([1])))
# {'not': {'enum': [1, True]}}
to_json_schema(Schema(All([str], Unique())), strict=True)
# {'type': 'array', 'items': {'type': 'string'}, 'uniqueItems': True}
```

Two options tune the widening:

- `strict=True` raises `SchemaError` for a construct with no JSON Schema form (an
  unknown validator, a `Coerce` with a non-type target, an `enum` member with no
  JSON representation), instead of widening to `{}`.
- `custom_serializer` is called first for each node and may return a dict to
  override the rendering, or the `UNSUPPORTED` sentinel to defer to the default,
  the same hook [`to_openapi`](/guides/openapi/) takes.

A subclass of a Probatio validator (or of `Schema`) that brings its own `__call__`
counts as an unknown validator: the override decides what it accepts, so it
widens, and a `custom_serializer` can still render it.

```python
from probatio import Schema, to_json_schema
from probatio.codecs import UNSUPPORTED


def as_password(node):
    if node is str.strip:
        return {"type": "string", "writeOnly": True}
    return UNSUPPORTED


to_json_schema(Schema({"token": str.strip}), custom_serializer=as_password)
# {'type': 'object', 'properties': {'token': {'type': 'string', 'writeOnly': True}}, 'additionalProperties': False}
```

## Supported keywords

`from_json_schema` understands the keywords below. A purely descriptive keyword
it does not read (`title`, `examples`) is ignored, so a partial schema still
yields a usable validator. A _restrictive_ keyword it cannot honor
(`if`/`then`/`else`, `patternProperties`, `dependentSchemas`, `dependencies`,
`unevaluatedProperties`, `unevaluatedItems`, `$dynamicRef`, `$recursiveRef`) is
refused with a `SchemaError` rather than silently dropped, so an untrusted schema
is never quietly widened to accept what its author meant to forbid.
`dependentRequired` is honored: an all-or-none group maps to an `Inclusive`
group, and any other entry to a `RequiredWith` (see below).
`propertyNames` is honored: a mapping key is itself validated by a schema, so it
becomes the key validator of the mapping (see below). The object and array
keywords apply even on a node without a `type` (scoped to instances of their
type, as the spec says). `to_json_schema` emits the same constructs in the other
direction.

| Area    | Keywords                                                                                                                                                                           |
| ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Objects | `properties`, `required`, `additionalProperties`, `propertyNames`, `minProperties`, `maxProperties`, `dependentRequired`                                                           |
| Arrays  | `items`, `minItems`, `maxItems`, `prefixItems`, `uniqueItems`, `contains`, `minContains`, `maxContains`                                                                            |
| Strings | `minLength`, `maxLength`, `pattern`, `format` (`date`, `date-time`, `time`, `email`, `uri`, `ipv4`, `ipv6`, `uuid`, `hostname`, `byte`), `writeOnly`, `contentEncoding` (`Base64`) |
| Numbers | `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf` (a fractional factor like `0.1` too)                                                                    |
| Values  | `enum`, `const`, `not`, `type` (including a type array like `["string", "null"]`)                                                                                                  |
| Compose | `anyOf`, `oneOf`, `allOf`, `$ref` (a local JSON pointer, or a plain-name `$anchor`)                                                                                                |

The named validators map to JSON Schema like this, and decode back into the
matching validator (a `writeOnly` property decodes to a `Secret` key), so they
round-trip. The one exception is an empty `ExactSequence`: without `prefixItems`
its document is a plain empty array, which decodes to a list schema with a
`Length` that accepts the same values:

| Probatio construct            | JSON Schema output                                                                                                                   |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `ExactSequence`               | `prefixItems` (with `items: false`, matching `minItems`/`maxItems`); an empty one leaves `prefixItems` out, since it cannot be empty |
| `Unique`                      | `uniqueItems`; reported unless the parts before it in an `All` check the items as one plain type                                     |
| `Contains`                    | `contains`                                                                                                                           |
| `Equal` / `Literal`           | `const` (`type: null` for a `None` target)                                                                                           |
| `NotIn`                       | `not` over an `enum`, with `true` beside a `1` and `false` beside a `0`, and the other way round                                     |
| `In` (`fold_case`, `space`)   | `type: string` when every member is a string, else open; `strict=True` refuses                                                       |
| `Match` with flags            | a plain string when a flag like `re.IGNORECASE` or Python-only syntax changes what it matches; `strict=True` refuses                 |
| `Email` / `Email()`           | `format: email`                                                                                                                      |
| `Url` / `Url()` / `FqdnUrl()` | `format: uri`                                                                                                                        |
| `Datetime` / `Date` / `Time`  | `format: date-time` / `date` / `time` (a custom `strptime` format has no JSON Schema equivalent, so it exports as a plain string)    |
| `IPv4Address` / `IPv6Address` | `format: ipv4` / `ipv6`                                                                                                              |
| `UUID`                        | `format: uuid`                                                                                                                       |
| `Hostname` / `Fqdn`           | `format: hostname`                                                                                                                   |
| `Port`                        | a bounded integer                                                                                                                    |
| `MultipleOf`                  | a `number` with `multipleOf`                                                                                                         |
| `Secret` key                  | its property with `writeOnly: true`                                                                                                  |
| `Base64`                      | `contentEncoding: base64`                                                                                                            |
| `Inclusive` group             | `dependentRequired` (all-or-none); the symmetric map decodes back to an `Inclusive` group                                            |
| Variable key validator        | `propertyNames`, for a mapping that declares no properties (a plain `str` key emits nothing: it accepts every JSON key)              |

Combinators and a few more constructs also render, though most have no inverse
so they do not round-trip:

| Probatio construct               | JSON Schema output                                                                                                                                                                                                                                                                                                                                                                                           |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `Any` / `Or`                     | `anyOf` (one branch renders as that branch alone, none as `not: {}`)                                                                                                                                                                                                                                                                                                                                         |
| `Union` / `Switch`               | `anyOf` (the discriminant is an optimization, so any branch is allowed)                                                                                                                                                                                                                                                                                                                                      |
| `All` / `And`                    | one merged object, or `allOf` when two validators disagree on a keyword                                                                                                                                                                                                                                                                                                                                      |
| `Maybe`                          | `anyOf` with `{"type": "null"}`                                                                                                                                                                                                                                                                                                                                                                              |
| `SomeOf`                         | `oneOf` (exactly one), `anyOf` (at least one), or `allOf` (all)                                                                                                                                                                                                                                                                                                                                              |
| A leading `EnsureList`           | `anyOf` of whichever unwrapped forms it reaches, beside the list. The scalar branch needs room for one item and an item a lone value can be, and takes on a `contains` as well; the `null` branch needs room for an empty list, which `contains` never leaves. Anything the branches cannot be read off, a keyword asserting about the list as a whole among it, widens instead, which `strict=True` reports |
| `Msg`                            | the wrapped validator's shape (the message has no JSON Schema equivalent)                                                                                                                                                                                                                                                                                                                                    |
| An `enum.Enum` class             | `enum` of the member values                                                                                                                                                                                                                                                                                                                                                                                  |
| `Self`                           | `{"$ref": "#"}` (a recursive reference to the document root); one bound to a nested scope refers to that scope, which moves into `$defs` and is referenced by name (see below)                                                                                                                                                                                                                               |
| `Alias`                          | one property per accepted name (plus `anyOf` of `required` when required); with `accept_canonical=False` the canonical name is an open property, since the engine drops it without validating                                                                                                                                                                                                                |
| `Any` key of literal names       | one property per name (plus `anyOf` of `required` when the key is required)                                                                                                                                                                                                                                                                                                                                  |
| A group keyed on an `Any`        | one member satisfied by any of its names, so the group renders under `allOf` rather than `dependentRequired`; a name another key can also match carries no rule at all                                                                                                                                                                                                                                       |
| `Exclusive` group                | at-most-one (`not` over the pairs), or `oneOf` when the group is required                                                                                                                                                                                                                                                                                                                                    |
| `AtLeastOne` / `ExactlyOne`      | `anyOf` / `oneOf` over the per-key `required`                                                                                                                                                                                                                                                                                                                                                                |
| `AtMostOne` / `AllOrNone`        | at-most-one (`not` over the pairs) / `dependentRequired`; a key that is not a plain string has no spelling, so the rule widens                                                                                                                                                                                                                                                                               |
| `RequiredWith`                   | `dependentRequired`, which decodes back to `RequiredWith`, or an `anyOf` implication when every trigger has to fire                                                                                                                                                                                                                                                                                          |
| `RequiredWithout` / `RequiredIf` | `anyOf: [{not: trigger}, {required: ...}]`; `RequiredIf` compares with `const`, so a value with no JSON form widens                                                                                                                                                                                                                                                                                          |
| `Duration` / `AsTimedelta`       | `format: duration`, which has no decoder, so it decodes to a plain string                                                                                                                                                                                                                                                                                                                                    |

The known widener: JSON Schema has a single `hostname` format, so both
`Hostname` and `Fqdn` export to it and decode back as `Hostname`, meaning a
round-tripped `Fqdn` accepts a dotless host the original would reject. Pin it
with a `pattern` or an explicit check if the distinction matters. A `format` is
an annotation unless the consumer asserts it, so an exactly-one `SomeOf` over one
renders `anyOf`, where `oneOf` would turn away a value both branches match.

An `Inclusive` group round-trips through `dependentRequired`. `to_json_schema`
emits the symmetric all-or-none map (every member requires every other), and
`from_json_schema` reads that shape back into an `Inclusive` group per connected
set of mutually dependent optional properties. Any other entry (`tls` requires
`cert`, but not the reverse, or a group with a required or undeclared member)
decodes to a `RequiredWith` with that one trigger, which is exactly what the entry
says. It judges the instance as it came in, so a `default` filled in for a
missing name does not satisfy it. A `RequiredWith` goes out as
`dependentRequired` again, so the round trip settles.

<!-- verify: raises MultipleInvalid -->

```python
from probatio import from_json_schema

schema = from_json_schema(
    {
        "type": "object",
        "properties": {"tls": {"type": "boolean"}, "cert": {"type": "string"}},
        "dependentRequired": {"tls": ["cert"]},
    },
)
schema({"cert": "pem"})
# {'cert': 'pem'}
schema({"tls": True})
# MultipleInvalid: 'cert' is required when 'tls' is present at 'cert'
```

`propertyNames` maps onto the key side of a mapping, where probatio already
validates keys with a schema. `{"propertyNames": {"enum": ["a", "b"]}}` decodes
to `{In(["a", "b"]): ...}`, so a key outside the set is rejected instead of
quietly accepted, and `to_json_schema` emits the keyword back for a restrictive
key validator. The two directions treat a permissive key schema differently, on
purpose. Decoding keeps `{"type": "string"}` as the mapping's `str` key, because
a decoded schema also runs against Python mappings, where a non-string key is
reachable and should be rejected; only `{}` and `true`, which accept anything at
all, are dropped. Encoding drops a plain `str` key, since every JSON property
name is a string and emitting it would add noise to every record schema.

The encoder emits the keyword only for a mapping that declares no properties: JSON
Schema applies `propertyNames` to declared names too, while a probatio literal
key is matched ahead of the variable keys and never sees them, so emitting it
beside a declared property would reject input the schema accepts. Dropping it
widens instead, the direction the encoder is allowed to be wrong in.

This matters in practice: Zod emits `propertyNames` for every `z.record(...)` and
Pydantic emits it for a `dict` keyed by a `Literal`, which makes the keyword
common in machine-generated schemas such as MCP tool definitions.

`oneOf` decodes with its exact semantics (a value must match exactly one branch,
so one matching two or more is rejected), unlike the looser `anyOf`.

A declared `properties` set without `additionalProperties` decodes as a closed
object: an undeclared key is rejected. That is stricter than JSON Schema, where
an object stays open unless `additionalProperties` says otherwise, and it is on
purpose: a typo in a key fails loudly instead of being ignored. It only holds
where it is a narrowing, though. Anywhere inside `allOf`, `anyOf`, `oneOf` or
`not`, nested properties, items and `$ref` targets included, objects decode open
as the spec says. Closed under `not`, an object would turn the negation into a
widening; closed under `allOf`, two branches would reject each other's names. An
explicit `additionalProperties` (`false`, `true` or a schema) keeps its meaning
everywhere. A closed object beside an `allOf`, `anyOf` or `oneOf` also admits
every name those branches declare, and reads open when a branch admits names it
does not list (`additionalProperties: true` or a schema, or `propertyNames`
without `additionalProperties: false`):

```python
from probatio import from_json_schema

schema = from_json_schema(
    {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "allOf": [{"properties": {"port": {"type": "integer"}}}],
    },
)
schema({"name": "web", "port": 8080})  # {'name': 'web', 'port': 8080}
```

The same document rejects `{"name": "web", "colour": "red"}`: `colour` is
declared nowhere, so the strict default still applies to it. Collecting those
branch names has a cost per object, so one decode gets a fixed budget for it.
In a document large enough to spend that budget, a closed object beside a
combinator reads open instead, which is what JSON Schema says anyway: the strict
default gives way there, the spec's own reading does not.

A `Self` means "the nearest schema of its own around me". At the top level that is
the whole document, `{"$ref": "#"}`. It can also be bound to something nested: a
nested `Schema`, a `Maybe`, a `Msg`, or one position of an `ExactSequence` (`Any`,
`All`, `SomeOf` and plain dicts and lists share the scope around them). Such a
scope is rendered once, under `$defs` at the root, and every `Self` bound to it is
a reference to that definition:

```python
from probatio import Any, Match, Schema, Self, to_json_schema

element = Schema(Any(Match(r"^str$"), {str: Self}))
config = Schema({"name": str, "schema": {str: element}})

to_json_schema(config)["properties"]["schema"]["additionalProperties"]
# {'$ref': '#/$defs/schema1'}

to_json_schema(config)["$defs"]["schema1"]
# {"anyOf": [{"type": "string", "pattern": "^str$"},
#            {"type": "object", "properties": {},
#             "additionalProperties": {"$ref": "#/$defs/schema1"}}]}
```

The definitions are named `schema1`, `schema2` and so on, in the order a `Self`
first refers to each scope, so the same schema always gives the same document. A
scope nothing refers to stays inline, and without a nested `Self` the encoder adds
no `$defs`. The same `Schema` instance used in several places is one definition.
For a `Maybe` the definition is the wrapped schema alone: a nested `Self` does not
take on the `null` the `Maybe` adds, which stays beside the reference. Because the
definition is exact, `strict=True` has nothing to refuse. When a custom serializer
already put a `$defs` in the document, the definitions are added to it. If it
already uses one of the generated names, the conversion raises `SchemaError`.

One construct gives up some precision next to a `Self`. A `SomeOf` that wants
exactly one branch renders as `oneOf` only when every branch is known to be exact,
and a `Self` refers to a schema that is still being rendered at that point. Such a
`SomeOf` with a `Self` among its branches renders as `anyOf`, which never rejects
a value the schema accepts. It is a loss all the same, so `strict=True` refuses
it.

A decoded `$ref` goes back out the same way. `to_json_schema` renders its target
once, under `$defs` at the root, and every use as a reference to it, recursive or
not. A reference that pointed at one definition under `$defs`, `definitions` or
OpenAPI's `components/schemas` keeps that definition's name, so a round trip
gives the names back:

```python
from probatio import from_json_schema, to_json_schema

schema = from_json_schema(
    {
        "type": "object",
        "properties": {
            "home": {"$ref": "#/$defs/address"},
            "work": {"$ref": "#/$defs/address"},
        },
        "$defs": {"address": {"type": "string", "minLength": 2}},
    },
)
to_json_schema(schema)["properties"]
# {'home': {'$ref': '#/$defs/address'}, 'work': {'$ref': '#/$defs/address'}}
to_json_schema(schema)["$defs"]
# {'address': {'type': 'string', 'minLength': 2}}
```

A `$ref` is a URI, so its fragment is percent-decoded before it is read as a
pointer: `#/$defs/a%20b` names the definition `a b`, and `%2F` separates
segments. A plain-name fragment (`#item`) names the subschema that declares
`"$anchor": "item"` (or `$dynamicAnchor`). The decoder reads the document as one
resource, so an anchor that is missing, declared twice, or sits under a nested
`$id` (which starts a resource of its own) is refused with a `SchemaError`,
and so is a plain-name reference made from under a nested `$id`, which names an
anchor of that resource rather than of the document.
An anchor inside a keyword the decoder does not know, like an `x-` extension,
still counts as a declaration.

Any other target, the document root (`#`), a pointer into a property or an
anchor, gets a generated name, as does a name a reference would have to
percent-encode (a space, a `%`, anything outside plain ASCII letters, digits, `.`,
`_`, `-`, `~` and `/`).
The generated names come from the same pool as those of a nested `Self`, so the
two never collide, and a name that is taken gets a numeric suffix (`address_2`).
That happens when the decoder built one target twice: inside `allOf`, `anyOf`,
`oneOf` or `not` objects decode open, so the same `$ref` there and outside is two
definitions. Inside its own definition a reference refers to a schema still being
rendered, so an exactly-one `oneOf` around it renders as `anyOf`, as beside a
`Self`. `to_openapi` still renders a decoded `$ref` open (`{}`), which
`strict=True` refuses.

`prefixItems` is honored closed (`items: false`) and with a tail. As in JSON
Schema it validates the positions that are present, so a shorter array is valid
and only `minItems` makes positions mandatory. Past the positions, `items` says
what each further item must be, and without `items` it may be anything. When a
closed array's `minItems` and `maxItems` both equal the number of positions it
decodes to an `ExactSequence`; otherwise it decodes to one validator that checks
the length range, each position present and each item of the tail, in time
linear in the length of the array (a list only, like a plain array).
`to_json_schema` and `to_openapi` for 3.1.0 write it back as `prefixItems` with
its `items` (`false` for a closed array, left out for a tail that takes
anything), plus `minItems` and `maxItems` where they narrow the range. OpenAPI 3.0
has no `prefixItems`, so there only the length range is written and the
positions and the tail are a reported loss, which `strict=True` refuses.
`uniqueItems`, `contains`, `minContains` and `maxContains` apply beside it as
they do on a plain array.

A `multipleOf` with a whole factor decodes to `MultipleOf`. A fractional one, like
`0.1`, decodes to a check of its own, which asks what JSON Schema validators ask:
does the value divided by the factor, in binary floating point, come out whole?
That matches the `jsonschema` package and Ajv exactly, including where binary
floating point surprises: `0.1` has no exact binary form, so `0.3` is not a
multiple of it there, and not here either. A count keyword (`minItems`,
`maxLength`, `minContains` and the rest) written as a whole float, like `2.0`,
reads as the integer it is in JSON.

`const` and `enum` on the same node both apply: a value has to satisfy each.
`default` is an annotation and never makes an instance invalid. A property's
`default` fills in an absent key only when the property's own schema accepts it;
otherwise it is left out, so the key stays optional and is not rejected. That
check runs the decoded schema once, so it is bounded: the default is left out
without being checked when it is large (more than 256 characters and members
together), or when the property's schema spreads out to more than ten thousand
nodes once its references are followed. The larger the default, the smaller that
second limit. Inside `allOf`, `anyOf`, `oneOf` or `not`, and in a `$ref` beside
a keyword that validates (such as `type`, `required`, `enum` or a combinator), a
`default` is never filled in: that output feeds the next branch or the node's
other checks, so a filled-in key would satisfy a `required` the instance never
met. A `$ref` beside only annotations like `title` or `description` fills its
defaults like a lone one.

`from_openapi` adds the OpenAPI `nullable` keyword, covered in
[OpenAPI](/guides/openapi/).

:::note[The JSON data model]
The decoder follows JSON's types, not Python's. A decoded `{"type": "integer"}`
rejects `True` (a boolean is not a JSON number) and accepts `1.0` (a number with
no fractional part), and a decoded `enum` or `const` keeps booleans distinct from
`1` and `0`. On the encode side, `Datetime`, `Date`, and `Time` render ISO
strings, and a decoded `format: date-time` accepts RFC 3339 timestamps (a `Z` or
a numeric offset, with or without fractional seconds). A decoded `pattern` reads
the ECMA-262 way, as every JSON Schema validator does: `{"pattern": "^\\d+$"}`
rejects `"١٢"` and `"12\n"`.
:::

## Untrusted input is the default assumption

`from_json_schema` and `from_openapi` treat their input as untrusted. A JSON
Schema can arrive from anywhere, and two of its constructs can wreck a naive
decoder: a `pattern` that backtracks catastrophically, and a document nested deep
enough to overflow the Python stack. Both are refused with `SchemaError` rather
than hanging or crashing.

A nested unbounded quantifier like `(a+)+` is the classic catastrophic regular
expression. Probatio refuses to compile it:

<!-- verify: raises SchemaError -->

```python
from probatio import from_json_schema

from_json_schema({"type": "string", "pattern": "(a+)+$"})
```

A pathologically deep document hits the same wall: past a generous depth limit,
the decoder raises `SchemaError` instead of recursing into a `RecursionError`.

:::caution[The guards are conservative]
Both safeguards err toward refusing. An unusual but legitimate schema, a deeply
nested one or a pattern that only looks dangerous, can trip them. That is the
trade: a clean `SchemaError` you can catch beats a hang you cannot. If you
control the source and trust it, validate the result, not the schema.
:::
