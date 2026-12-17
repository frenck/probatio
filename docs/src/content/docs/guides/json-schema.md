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

This page is the home of what the codecs share. [OpenAPI](/guides/openapi/)
covers what `to_openapi` and `from_openapi` add on top, and [Field
lists](/guides/field-lists/) the flat shape config frontends consume. For how
every single building block renders, through every encoder, see [Codec
coverage](/reference/codec-coverage/).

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
express and widens what it cannot, down to an open schema (`{}`).
`from_json_schema` ignores purely descriptive keywords but refuses a restrictive
keyword it cannot honor (see [decoding](#decoding)). Treat a round trip as "the
validatable shape survives", not "byte for byte identical".
:::

## The contract

Every encoder (`to_json_schema`, `to_openapi`, `to_field_list`) works to one
rule: the document describes the values to send, and it is never narrower than
the schema, apart from a short list of named exceptions. Where an encoder cannot
say exactly what a construct accepts, it says less: an open `{}`, or a looser
keyword. Wider is allowed. And on `to_json_schema` and `to_openapi`,
`strict=True` turns a rendering the encoder knows is lossy into a `SchemaError`.
`to_field_list` has no strict mode.

### What the document describes

For most schemas the values to send are exactly what the schema accepts. A
validator that converts, or that takes more than one form of a value, is the
exception: the document asks for the form a producer should send (a form, a
generated client, an LLM filling in a tool call), not every input the schema
would take and repair.

```python
from probatio import All, Coerce, Range, Schema, to_json_schema

schema = Schema({"port": All(Coerce(int), Range(min=1, max=65535))})

schema({"port": "8080"})  # {'port': 8080}
to_json_schema(schema)["properties"]["port"]
# {'type': 'integer', 'minimum': 1, 'maximum': 65535}
```

The schema accepts the string `"8080"` and turns it into a number. The document
asks for the number. So the document is not a filter for raw input: a value the
schema only accepts by converting it may not pass the document.

Each such narrowing has a name, and the set is closed. The [codec coverage
legend](/reference/codec-coverage/#why-a-document-may-be-narrower) defines all
eight and marks every cell that uses one. In short:

- A validator that **converts** renders the type it converts to. `Coerce(int)`
  is an `integer` and `Clamp(0, 10)` its range, though the schema also takes
  `"8080"` and `15`.
- A validator that **parses** into a Python object renders the form it reads.
  `IPv4Address()` is a string with `format: ipv4`, and `Duration()` a string
  with `format: duration`, though their parsers take more.
- A **second spelling** goes as the plain one. `Percentage()` takes `75` and
  `"75%"`, and renders as a `number` from 0 to 100.
- A **declared type** renders as declared. `list[int]` is an array of integers,
  though the schema runs `list(value)` and does not check the items.
- **JSON equality** is not Python's: `Equal(1)` accepts `True`, the document
  asks for `1` (see [equality](#equality)).
- A pattern reads in the **regex dialect** of JSON Schema (see
  [patterns](#patterns)).
- A typed plain callable renders its **parameter hint** in `to_openapi`, which
  the callable does not enforce.
- An **uncalled factory** like `Email` accepts anything, and `to_json_schema`
  renders the validator it would build.

### Strict mode

`strict=True` raises `SchemaError` where the encoder knows its document is
lossy: a construct with no JSON Schema form (an unknown validator, a `Coerce`
with a non-type target, an `enum` member with no JSON representation), a part it
leaves out, or a fallback it takes because it cannot prove a rendering exact.

```python
from probatio import Schema, Unique, to_json_schema

to_json_schema(Schema(Unique()))
# {'type': 'array', 'uniqueItems': True}
```

That document is quietly wider and narrower than `Unique()`, so
`to_json_schema(Schema(Unique()), strict=True)` raises instead.

Strict is not a promise of exactness, though. A validator whose check has no
keyword at all renders as its type, and strict lets that through: `ASCII()` is
a `string`, `Hostname()` a string with an advisory `format`. Those cells read
`wider` without a refusal on the [codec coverage](/reference/codec-coverage/)
page. The other way round, a document that is exact on every value the
coverage tests try can still be refused, where the encoder took a fallback it
cannot prove harmless.

A subclass of a Probatio validator (or of `Schema`) that brings its own
`__call__` counts as an unknown validator: the override decides what it accepts,
so it widens, and strict refuses it.

### Overriding a node

All three encoders take a `custom_serializer`. It is called first for each node
of the schema and returns a dict to render that node, or the `UNSUPPORTED`
sentinel (exported from the top level) to leave it to the default. Handle the
one or two constructs you need and defer everything else:

```python
from probatio import UNSUPPORTED, Schema, to_json_schema


def as_password(node):
    if node is str.strip:
        return {"type": "string", "writeOnly": True}
    return UNSUPPORTED


to_json_schema(Schema({"token": str.strip}), custom_serializer=as_password)
# {'type': 'object', 'properties': {'token': {'type': 'string', 'writeOnly': True}}, 'additionalProperties': False}
```

What the hook returns goes into the document as is, so it is yours to keep
exact, and strict does not check it. `to_openapi` passes the same node to the
hook; the [field list](/guides/field-lists/#a-custom-serializer-hook) wraps
the hook's result in the key's facets.

### Describing a callable

A plain function is a black box to the encoders: `to_json_schema` renders it
open (and strict refuses it), and `to_field_list` raises. `to_openapi` renders
the type hint on the function's first parameter when it can read one; without
one it renders the function open too, and strict refuses it.
The person who wrote the function knows what it validates to, though, and can
say so once, on the function, with `__probatio_encode_as__`. It holds a Probatio
schema (anything `Schema()` accepts), and every encoder renders that schema in
the function's place, exactly as if it were written there:

```python
from probatio import All, Range, Required, Schema, to_field_list, to_json_schema


def port(value):
    value = int(value)
    if not 1 <= value <= 65535:
        raise ValueError("not a port")
    return value


port.__probatio_encode_as__ = All(int, Range(min=1, max=65535))

schema = Schema({Required("port"): port})
schema({"port": "8080"})  # {'port': 8080}
to_json_schema(schema)["properties"]["port"]
# {'type': 'integer', 'minimum': 1, 'maximum': 65535}
to_field_list(schema)
# [{'type': 'integer', 'valueMin': 1, 'valueMax': 65535, 'name': 'port', 'required': True}]
```

The description follows [the contract](#the-contract) like everything else the
encoders render: the document describes the values to send, and the description
is rendered by the same rules as anything written in its place. `port` also takes
the string `"8080"`, and the document asks for the number, the same as for
`Coerce(int)`. A description that parses, like `AsDatetime()`, asks for the form
it reads, a date-time string, not the `datetime` it returns. Nothing checks a description against the function, so a
wrong one gives a wrong document.

Because the description is a schema and not a finished document, each encoder
applies its own rules to it: both OpenAPI versions, the field list, strict mode
(a description holding something with no form is refused like it would be
anywhere), and merging with its neighbors in an `All`. A function is not the
only thing that can carry it. Any node may, callable or not, the way any node
may carry `__probatio_json_format__`:

- A validator instance can set it as a class attribute, or as a `property` that
  builds the schema from the instance's own settings. It is read once per
  encoder call.
- A bound method reads it off its function, so a method described once is
  described on every instance. A proxy that hands attribute reads on to its
  target does the same.
- A class used as a schema can set it as a class attribute. Only a value the
  class or one of its bases sets counts, and a `property` (which is for the
  instances) does not.
- A subclass of a Probatio validator with its own `__call__`, which otherwise
  renders open (see [strict mode](#strict-mode)), renders its description.
- A mapping key is read as its description written in place, markers
  included: a key described as `Required("port")` is the required property
  `port`.

In one place a description is not quite the same as writing it in place. A
`Unique` after a plain `[str]` in an `All` renders exactly, since nothing before
it changed the items. A described step says what it hands on, not that it kept
the items it got, so a `Unique` after one is the usual approximation, and strict
mode refuses it.

`None` means no description. A description that holds its own node (directly,
or through other described callables) renders that inner node as if it had no
description, instead of looping: a plain function there is the opaque callable
it is, a built-in validator its usual rendering.

`__probatio_encode_as__` is for the author of a validator, `custom_serializer`
for the consumer of a schema: the hook says what a callable is, once, wherever
it is used, and the serializer decides how one call renders. When both apply,
the `custom_serializer` runs first on the node itself and wins. When it returns
`UNSUPPORTED`, the description renders, and the serializer is still offered
every node inside it. A description goes before everything an encoder reads off
the node itself, `__probatio_json_format__` included. Validation, compiled
schemas and the decoders never read it.

## How a schema renders

`to_openapi` shares the rules in this section with `to_json_schema`; the
[OpenAPI guide](/guides/openapi/) covers where its rendering differs.

### All, and types that travel with a bound

An `All` is a pipeline: each part gets what the part before it returned. The
document describes the input, so the parts are rendered together as one
description of the value sent, for as long as they see that value. Where the
encoder knows a part changes the value in a way the later parts depend on (a
mapping that drops unknown keys, a list made or thinned out, a subclass with its
own `__call__`), it leaves those later parts out and strict refuses it.

A converter is one such part. First in the `All`, it renders as its target with
the parts after it, since sending the target form passes through unchanged:
`All(Coerce(int), Range(min=1))` is an integer of at least 1. After another
part, the parts before it describe the input and its target describes the
output, which no value need be both. So the converter and every part after it
are left out: `All(str, Coerce(int))` renders as a string, which is wider, and
strict refuses it. A converter is a `Coerce`, also inside a `Msg`, first in a
nested `All`, or reached through a description. A part that converts later
inside it, like a nested `All(str, Coerce(int))`, renders as what it takes, and
the parts after it are left out the same way. So does an `Any`, `Union` or
`SomeOf` with a converter in a branch, since the branch that passes decides the
type it hands on. A `Maybe` counts as what it wraps. A list or mapping part is
the same pipeline one level down, per item and per key:
`All([str], [Coerce(int)])` renders as an array of strings, reported, while
`All([Coerce(int)], [int])` stays an array of integers. A plain callable, like
Home Assistant's `cv.string`, is taken to hand on the value it got, and the
pipeline goes on past it. A converter after parts that render as nothing, like
such a callable, still sees the input, so nothing is cut. A nested `All` counts
what the enclosing one described before it: `All(str, All(Length(), Coerce(int)))`
renders as a string, reported. A `custom_serializer` answer for a converter, or for a node
around it, stands, and nothing is cut.

```python
from probatio import All, Coerce, Range, Schema, to_json_schema

to_json_schema(Schema(All(Coerce(int), Range(min=1))))
# {'type': 'integer', 'minimum': 1}
to_json_schema(Schema(All(str, Coerce(int))))
# {'type': 'string'}
```

`Range`, `Clamp`, `MultipleOf` and `Length` reject a value they cannot measure,
so their keywords travel with a type. On its own a `Range` is a `number`. A
bounded `Length` on its own is one branch per sized type (`string`, `array`,
`object`), with the bounds on that type's keyword: `Length` takes all three, and
`minLength` alone constrains only strings and lets `5` through. `NonEmpty()` is
`Length(min=1)`. In an `All` whose parts merge into one schema, a number bound
takes the `type` a sibling gives, and a `Length` takes a sibling's `string`,
`array` or `object`; beside any other type the length keeps its branches. Parts
that conflict stay apart under `allOf`, each typed on its own. An unbounded
`Range()` or `Length()` checks nothing and renders as `{}`.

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

### Patterns

A `Match` is anchored at the start, since `Match` is and a `pattern` is not:
`Match("a")` renders `^(?:a)`, and a pattern that already starts with `^` goes
as written, unless a top-level `|` leaves another branch unanchored:
`Match("^a|b")` renders `^(?:^a|b)`. A consumer reads it as ECMA-262, the regex dialect of JSON Schema
and OpenAPI. The two dialects differ at the edges: Python's `$` also matches
before a final line break, its `.` takes a `\r`, and its `\d` and `\w` take any
Unicode digit or letter where ECMA's take ASCII. So `Match(r"^\d+$")` accepts
`"12\n"` and `"١٢"`, and the document does not. Neither is a value a producer
means to send, so the pattern goes as written, `strict=True` included.

Where ECMA would read a pattern wider, the `pattern` is left out and strict
refuses it: ECMA's `\D` and `\W` (or a `[^\d]`) take `"١٢"`, which Python's
reject, and `\b` and `\B` differ both ways. Under `re.ASCII`, `\d`, `\w` and
`\b` read the same in both. The two dialects' whitespace differs too (ECMA's has
`U+FEFF` and lacks `\x1c` to `\x1f` and `U+0085`), so `\s` and `\S` go as the
list of what Python's `\s` matches, exactly. A flag that changes what a pattern
matches, like `re.IGNORECASE`, or syntax only Python has, leaves a plain string,
which strict refuses as well. As with [equality](#equality), a `not` or an
exactly-one `SomeOf` would turn the narrowing into a widening, so there the
encoder falls back and strict refuses it.

```python
from probatio import Match, Schema, to_json_schema

to_json_schema(Schema(Match(r"^\d+$")), strict=True)
# {'type': 'string', 'pattern': '^\\d+$'}
to_json_schema(Schema(Match(r"^\D+$")))
# {'type': 'string'}
```

### Equality

Python counts `True` equal to `1`, so `Equal(1)` and `In([1, 2])` accept `True`,
and JSON Schema does not let `true` match `1`. The document asks for the `1`,
which is what to send. Where that narrowing would turn into a widening, the
encoder covers it. `NotIn([1])` rejects `true` too, so its `not` lists `true`
beside `1`; a list or an object member holding a boolean, `0` or `1` cannot list
every mix, and strict refuses it. An exactly-one `SomeOf` over such a branch
renders `anyOf`, since `oneOf` would count one match where Python counts two,
and strict refuses that too.

`Unique()` counts `1` and `true` as one item and refuses an array of lists,
which `uniqueItems` does not, so strict refuses it unless the parts before it in
its `All` check the items as one plain type (`str`, `int`, `bool` or `None`) and
change nothing, as in `All([str], Unique())`. `All([Lower], Unique())` is
refused: its items render as strings, but `"A"` and `"a"` are lowercased into
duplicates first. So is `[float]`, which turns integers into floats, and past
2\*\*53 two integers JSON tells apart become one.

```python
from probatio import All, NotIn, Schema, Unique, to_json_schema

to_json_schema(Schema(NotIn([1])))
# {'not': {'enum': [1, True]}}
to_json_schema(Schema(All([str], Unique())), strict=True)
# {'type': 'array', 'items': {'type': 'string'}, 'uniqueItems': True}
```

### Formats and defaults

A `format` is an annotation unless the consumer asserts it, so a validator that
renders one is wider than its schema wherever the consumer does not. An
exactly-one `SomeOf` over a branch with a `format` renders `anyOf`, where
`oneOf` would turn away a value both branches match, and strict refuses it.
JSON Schema has a single `hostname` format, so both `Hostname` and `Fqdn` render
it and decode back as `Hostname`: a round-tripped `Fqdn` accepts a dotless host
the original would reject. Pin it with a `pattern` or an explicit check if the
distinction matters. `Datetime`, `Date`, `Time` and their `As*` parsers carry a
`format` only in their ISO form: a custom `strptime` format reads strings like
`"2024"`, which no `date-time` is, so it renders as a plain string.

A `DefaultTo` accepts any value, so all it carries is its default, as a
`default` annotation, or nothing when the default has no JSON form. Merged
beside a `type` its JSON type does not match, as in `All(str, DefaultTo(5))`,
the default is left out, since it could never apply.

### What each construct renders as

The named validators map onto JSON Schema keywords like this. Whether each one
is exact, wider or narrower is on the [codec
coverage](/reference/codec-coverage/) page.

| Probatio construct                     | JSON Schema output                                                                                                                                              |
| -------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Equal` / `Literal`                    | `const` (`type: null` for a `None` target)                                                                                                                      |
| `In`, an `enum.Enum` class             | `enum` of the members (values); with `fold_case` or `space` a plain string (open with a non-string member), since an enum cannot list the spellings             |
| `NotIn`                                | `not` over an `enum`, with `true` beside a `1` and `false` beside a `0`, and the other way round                                                                |
| `Contains`                             | `contains`                                                                                                                                                      |
| `Unique`                               | `uniqueItems`                                                                                                                                                   |
| `ExactSequence`                        | `prefixItems` with `items: false`, and `minItems`/`maxItems` pinning the length; an empty one leaves `prefixItems` out, since it cannot be empty                |
| `Email`, `Url` / `FqdnUrl`             | `format: email`, `format: uri`                                                                                                                                  |
| `Datetime` / `Date` / `Time`           | `format: date-time` / `date` / `time` (ISO form only)                                                                                                           |
| `Duration` / `AsTimedelta`             | `format: duration`                                                                                                                                              |
| `IPv4Address` / `IPv6Address` / `UUID` | `format: ipv4` / `ipv6` / `uuid`                                                                                                                                |
| `Hostname` / `Fqdn`                    | `format: hostname`                                                                                                                                              |
| `Base64`                               | `contentEncoding: base64`                                                                                                                                       |
| `Port`                                 | an `integer` from 1 to 65535                                                                                                                                    |
| `MultipleOf`                           | a `number` with `multipleOf`                                                                                                                                    |
| `Secret` key                           | its property with `writeOnly: true`                                                                                                                             |
| Variable key validator                 | `propertyNames` (see [property names](#property-names))                                                                                                         |
| `Any` / `Or`                           | `anyOf`; one branch renders as that branch alone, none as `not: {}`                                                                                             |
| `Union` / `Switch` / `TaggedUnion`     | `anyOf` (the discriminant is an optimization, so any branch is allowed)                                                                                         |
| `All` / `And`                          | one merged schema, or `allOf` where the parts disagree on a keyword; cut at a converter after another part (see [All](#all-and-types-that-travel-with-a-bound)) |
| `Maybe`                                | `anyOf` with `{"type": "null"}`                                                                                                                                 |
| `SomeOf`                               | `oneOf` (exactly one), `anyOf` (at least one), or `allOf` (all)                                                                                                 |
| `Msg`                                  | the wrapped validator's shape (the message has no JSON Schema form)                                                                                             |
| `Self`                                 | a `$ref` (see [definitions](#definitions-self-and-ref))                                                                                                         |

A leading `EnsureList` renders as an `anyOf` of the forms it wraps beside the
list. `EnsureList(item)` accepts what `All(EnsureList(), [item])` does, and
renders the same way. The scalar branch needs room for one item and an item a lone value can
be, and takes on a `contains` as well; the `null` branch needs room for an empty
list, which `contains` never leaves. Anything the branches cannot be read off,
a keyword asserting about the list as a whole among it, widens instead, which
strict refuses.

### Keys and the rules between them

A mapping renders as an object, closed (`additionalProperties: false`) under
the default `PREVENT_EXTRA` and open under `ALLOW_EXTRA` and `REMOVE_EXTRA`. A
[callable `extra`](/guides/dict-schemas-and-markers/#deciding-per-key) decides
per key, which no keyword can say, so it renders open too: wider wherever the
callable would reject a key, and strict refuses it. A key that is not a literal
name has no `properties` entry of its own:

- An `Alias` is one property per accepted name, plus an `anyOf` of `required`
  when it is required. With `accept_canonical=False` the canonical name is an
  open property, since the engine drops it without validating.
- An `Any` key of literal names is one property per name, plus an `anyOf` of
  `required` when the key is required.
- An `Inclusive` group is `dependentRequired`, every member requiring every
  other. An `Exclusive` group is at most one (`not` over the pairs), or `oneOf`
  when it is required.
- `AtLeastOne` and `ExactlyOne` are `anyOf` and `oneOf` over the per-key
  `required`, `AtMostOne` the `not` over the pairs, and `AllOrNone` the
  all-or-none `dependentRequired`.
- `RequiredWith` is `dependentRequired`, or an implication when every trigger
  has to fire. `RequiredWithout` and `RequiredIf` are an implication,
  `anyOf: [{not: trigger}, {required: ...}]`, rather than `if`/`then`, so one
  shape serves OpenAPI 3.0 as well.

A group member does not have to be a literal key. `Inclusive(Any("hours",
"minutes"), "d")` is one member that either name satisfies, and the rule is the
usual all-or-none. `dependentRequired` has no way to say "if this name is
present then at least one of those", so a group holding such a member renders
under `allOf` instead, and does not decode back to the marker.

A rule is only written for a key that certainly receives the names it lists.
Several things can take a name first: a literal key, an `Alias` under any of its
accepted names, another `Any` listing the same one, or a variable key such as
`{str: ...}`, which matches anything. Rather than model that precedence, the
encoder leaves the rule out whenever a name is not provably the key's own, so the
document stays wider rather than contradicting the schema. The properties are
rendered either way, and `Extra` never competes, being the catch-all for names
nothing else matched. A key that is not a plain string has no spelling at all,
and neither has a `RequiredIf` whose compared value JSON cannot hold, or holds
differently: `(1, 2)` would render as `[1, 2]`, which the tuple never equals.
Each of these widens, and strict refuses it.

### Property names

A key that matches by shape, like `{Match(r"^x-"): str}` or `{In(["a", "b"]):
int}`, renders as `propertyNames`. Only for a mapping that declares no
properties, though: JSON Schema applies `propertyNames` to declared names too,
while a Probatio literal key is matched ahead of the variable keys and never
sees them, so emitting it beside a declared property would reject input the
schema accepts. Dropping it widens instead. A plain `str` key renders nothing,
since every JSON property name is a string already.

### Definitions: Self and $ref

A `Self` means "the nearest schema of its own around me". At the top level that
is the whole document, `{"$ref": "#"}`. It can also be bound to something
nested: a nested `Schema`, a `Maybe`, a `Msg`, or one position of an
`ExactSequence` (`Any`, `All`, `SomeOf` and plain dicts and lists share the scope
around them). Such a scope is rendered once, under `$defs` at the root, and every
`Self` bound to it is a reference to that definition:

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
first refers to each scope, so the same schema always gives the same document.
A scope nothing refers to stays inline, and without a nested `Self` the encoder
adds no `$defs`. The same `Schema` instance used in several places is one
definition. For a `Maybe` the definition is the wrapped schema alone: a nested
`Self` does not take on the `null` the `Maybe` adds, which stays beside the
reference. When a custom serializer already put a `$defs` in the document, the
definitions are added to it. If it already uses one of the generated names, the
conversion raises `SchemaError`.

One construct gives up some precision next to a `Self`. A `SomeOf` that wants
exactly one branch renders as `oneOf` only when every branch is known to be
exact, and a `Self` refers to a schema that is still being rendered at that
point. Such a `SomeOf` renders as `anyOf`, which never rejects a value the
schema accepts, and strict refuses it.

A decoded `$ref` goes back out the same way. `to_json_schema` renders its target
once, under `$defs` at the root, and every use as a reference to it, recursive
or not. A reference that pointed at one definition under `$defs`, `definitions`
or OpenAPI's `components/schemas` keeps that definition's name, so a round trip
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

Any other target, the document root (`#`), a pointer into a property or an
anchor, gets a generated name, as does a name a reference would have to
percent-encode (a space, a `%`, anything outside plain ASCII letters, digits,
`.`, `_`, `-`, `~` and `/`). The generated names come from the same pool as
those of a nested `Self`, so the two never collide, and a name that is taken
gets a numeric suffix (`address_2`). That happens when the decoder built one
target twice: inside `allOf`, `anyOf`, `oneOf` or `not` objects decode open, so
the same `$ref` there and outside is two definitions. Inside its own definition
a reference refers to a schema still being rendered, so an exactly-one `oneOf`
around it renders as `anyOf`, as beside a `Self`.

A definition is written the moment its first reference is rendered. When the
construct around that reference widens afterwards (a `not` that opens up because
its contents came out wider, for example), nothing refers to the definition any
more. It is left out, together with anything only it referred to. A `$defs` entry a
custom serializer wrote is the serializer's and always stays.

## Decoding

`from_json_schema` understands the keywords below. A purely descriptive keyword
it does not read (`title`, `examples`) is ignored, so a partial schema still
yields a usable validator. A _restrictive_ keyword it cannot honor
(`if`/`then`/`else`, `patternProperties`, `dependentSchemas`, `dependencies`,
`unevaluatedProperties`, `unevaluatedItems`, `$dynamicRef`, `$recursiveRef`) is
refused with a `SchemaError` rather than silently dropped, so an untrusted
schema is never quietly widened to accept what its author meant to forbid. The
object and array keywords apply even on a node without a `type`, scoped to
instances of their type, as the spec says.

| Area    | Keywords                                                                                                                 |
| ------- | ------------------------------------------------------------------------------------------------------------------------ |
| Objects | `properties`, `required`, `additionalProperties`, `propertyNames`, `minProperties`, `maxProperties`, `dependentRequired` |
| Arrays  | `items`, `minItems`, `maxItems`, `prefixItems`, `uniqueItems`, `contains`, `minContains`, `maxContains`                  |
| Strings | `minLength`, `maxLength`, `pattern`, `format`, `writeOnly`, `contentEncoding` (`base64`)                                 |
| Numbers | `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`                                               |
| Values  | `enum`, `const`, `not`, `type` (including a type array like `["string", "null"]`)                                        |
| Compose | `anyOf`, `oneOf`, `allOf`, `$ref` (a local JSON pointer, or a plain-name `$anchor`)                                      |

A `format` decodes to the matching validator: `date-time`, `date` and `time`
to an RFC 3339 check, `email` to `Email()`, `uri` to `Url()`, `ipv4` and `ipv6`
to `IPv4Address()` and `IPv6Address()`, `uuid` to `UUID()`, `hostname` to
`Hostname()`, and `byte` (like `contentEncoding: base64`) to `Base64()`. Any other
format, `duration` included, decodes to a plain string. JSON Schema makes
`format` an annotation unless the consumer asserts it, so this is the spec's own
default; a schema that relies on an asserted `duration` gets a wider validator. A `writeOnly` property
decodes to a `Secret` key. `oneOf` decodes with its exact semantics (a value
must match exactly one branch), unlike the looser `anyOf`.

:::note[The JSON data model]
The decoder follows JSON's types, not Python's. A decoded `{"type": "integer"}`
rejects `True` (a boolean is not a JSON number) and accepts `1.0` (a number with
no fractional part), and a decoded `enum` or `const` keeps booleans distinct from
`1` and `0`. A decoded `format: date-time` accepts RFC 3339 timestamps (a `Z` or
a numeric offset, with or without fractional seconds). A decoded `pattern` reads
the ECMA-262 way, as every JSON Schema validator does: `{"pattern": "^\\d+$"}`
rejects `"١٢"` and `"12\n"`.
:::

### Closed objects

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

### Property names and dependent keys

`propertyNames` maps onto the key side of a mapping, where Probatio already
validates keys with a schema. `{"propertyNames": {"enum": ["a", "b"]}}` decodes
to `{In(["a", "b"]): ...}`, so a key outside the set is rejected instead of
quietly accepted. Decoding keeps `{"type": "string"}` as the mapping's `str`
key, because a decoded schema also runs against Python mappings, where a
non-string key is reachable and should be rejected; only `{}` and `true`, which
accept anything at all, are dropped. This matters in practice: Zod emits
`propertyNames` for every `z.record(...)` and Pydantic emits it for a `dict`
keyed by a `Literal`, which makes the keyword common in machine-generated
schemas such as MCP tool definitions.

`dependentRequired` decodes both ways round. The symmetric all-or-none map
`to_json_schema` writes for an `Inclusive` group reads back into an `Inclusive`
group, per connected set of mutually dependent optional properties. Any other
entry (`tls` requires `cert`, but not the reverse, or a group with a required or
undeclared member) decodes to a `RequiredWith` with that one trigger, which is
exactly what the entry says. It judges the instance as it came in, so a
`default` filled in for a missing name does not satisfy it. A `RequiredWith`
goes out as `dependentRequired` again, so the round trip settles.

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

### Arrays and numbers

`prefixItems` is honored closed (`items: false`) and with a tail. As in JSON
Schema it validates the positions that are present, so a shorter array is valid
and only `minItems` makes positions mandatory. Past the positions, `items` says
what each further item must be, and without `items` it may be anything. When a
closed array's `minItems` and `maxItems` both equal the number of positions it
decodes to an `ExactSequence`; otherwise it decodes to one validator that checks
the length range, each position present and each item of the tail, in time
linear in the length of the array (a list only, like a plain array). The
encoders write it back as `prefixItems` with its `items` (`false` for a closed
array, left out for a tail that takes anything), plus `minItems` and `maxItems`
where they narrow the range. OpenAPI 3.0 has no `prefixItems`; the [OpenAPI
guide](/guides/openapi/#what-30-cannot-say) says what it gets instead. `uniqueItems`, `contains`, `minContains` and
`maxContains` apply beside it as they do on a plain array.

A `multipleOf` with a whole factor decodes to `MultipleOf`. A fractional one,
like `0.1`, decodes to a check of its own, which asks what JSON Schema
validators ask: does the value divided by the factor, in binary floating point,
come out whole? That matches the `jsonschema` package and Ajv exactly, including
where binary floating point surprises: `0.1` has no exact binary form, so `0.3`
is not a multiple of it there, and not here either. A count keyword (`minItems`,
`maxLength`, `minContains` and the rest) written as a whole float, like `2.0`,
reads as the integer it is in JSON.

### References

A local `$ref` is resolved within the document. A `$ref` is a URI, so its
fragment is percent-decoded before it is read as a pointer: `#/$defs/a%20b`
names the definition `a b`, and `%2F` separates segments. A plain-name fragment
(`#item`) names the subschema that declares `"$anchor": "item"` (or
`$dynamicAnchor`). The decoder reads the document as one resource, so an anchor
that is missing, declared twice, or sits under a nested `$id` (which starts a
resource of its own) is refused with a `SchemaError`, and so is a plain-name
reference made from under a nested `$id`, which names an anchor of that resource
rather than of the document. An anchor inside a keyword the decoder does not
know, like an `x-` extension, still counts as a declaration.

### Values, const and defaults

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
