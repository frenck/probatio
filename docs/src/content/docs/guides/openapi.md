---
title: OpenAPI
description: Render a Probatio schema as an OpenAPI Schema object, build one back, and handle nullable.
---

OpenAPI Schema objects are JSON Schema with a few of their own rules. `to_openapi`
and `from_openapi` are the OpenAPI pair, exported from the top level. `from_openapi`
is the JSON Schema decoder plus the OpenAPI extras, so its supported keywords,
round-trip caveats, and untrusted-input guards match [JSON
Schema](/guides/json-schema/); read that page first. The `to_openapi` encoder is a
separate implementation (it targets OpenAPI 3.0 or 3.1 and takes a
`custom_serializer`), so its construct coverage differs from `to_json_schema` in
places. This page covers what OpenAPI adds.

## Both directions

`to_openapi(schema)` renders a schema as an OpenAPI Schema object.
`from_openapi(dict)` is the inverse: it builds a `Schema` back. Use the pair to
publish request and response schemas in the spec of an OpenAPI-described
service, straight from the validators you already run, or to build a validator
from a spec you consume. For LLM tool calling and MCP, which take JSON Schema
rather than OpenAPI, see the [LLM tool recipe](/recipes/llm-tools/).

```python
from probatio import Schema, Required, Optional, to_openapi

schema = Schema({Required("name"): str, Optional("port", default=8080): int})
to_openapi(schema)
# {'type': 'object', 'properties': {'name': {'type': 'string'}, 'port': {'type': 'integer', 'default': 8080}}, 'required': ['name'], 'additionalProperties': False}
```

A closed object emits `additionalProperties: False`, the same as `to_json_schema`.
An `ALLOW_EXTRA` object emits `additionalProperties: True`, and a `REMOVE_EXTRA`
object omits the keyword (it accepts extra keys but strips them, so the wire shape
is open). This is one of the places `to_openapi` diverges from voluptuous-openapi,
which omits the keyword on a closed object: `to_openapi` emits correct OpenAPI even
where the reference implementation does not.

A value that accepts anything (`object`, a callable without a type hint) renders as
the empty schema `{}`, in every position, the same as `to_json_schema`.
voluptuous-openapi renders `object` as a JSON object and gives any other untyped
property `type: string`; both reject values the validator accepts, so `to_openapi`
does neither. A bound with no type beside it (`Range`, `Clamp`, `MultipleOf`) is
typed `number` wherever it renders, as voluptuous-openapi does inside a property;
in an `All` that merges into one schema, it takes a sibling's type, as in
`All(int, Range(min=1))`, and parts that conflict stay apart under `allOf`, each
typed on its own. An enum is
typed only when every member shares one scalar type. A mixed enum
stays untyped, since a `string` stamp would reject the `1` in `In([1, "x"])`, and
so does one with a list or dict member, like `In([[1, 2], [3]])`. The enum under
a `NotIn`'s `not` is never typed: there a type only shrinks what is excluded, and
3.0 does not count `1.0` as an `integer`. An empty `In` accepts nothing, and 3.0
wants at least one enum member, so there it renders `{"not": {}}`. An `In` with
`fold_case` or `space` renders as a plain string (or open, with a non-string
member), because an enum cannot list the spellings it normalizes; `strict=True`
refuses that. A `Match` pattern is anchored at the start, since `Match` is and
an OpenAPI `pattern` is not. One whose flags change what it matches, like
`re.IGNORECASE`, renders as a plain string without its `pattern`, which
`strict=True` refuses as well. So does one that ECMA-262 would read wider, like
`\D` or `\b`; a `\d` or `\w`, which ECMA reads as ASCII only, stays, and `\s`
goes as the list of what Python's matches (see the JSON Schema guide). A bounded
`Length` on its own renders one branch per sized type (`string`, `array`, `object`) with the bounds on
that type's keyword, because
`Length` accepts all three and `minLength` alone constrains only strings. Beside a
sized type, as in `All(str, Length(min=1))`, the bounds land on that type's keyword
directly; beside anything else the branches stay and the rest is intersected with
them. An unbounded `Length()` accepts every value and renders as `{}`.
`NonEmpty` is `Length(min=1)` here, in both places.

A few more constructs render the way `to_json_schema` renders them, where
voluptuous-openapi leaves them open or says more than the validator does.
`Email()`, `Url()` and `FqdnUrl()` are strings with `format: email`, `uri` and
`uri`; the bare names, never called, keep voluptuous-openapi's untyped `format`.
`Datetime`, `Date`, `Time` and their `As*` parsers carry a `format` only in their
ISO form: a custom `strptime` format reads strings like `"2024"`, which no
`date-time` is, so it renders as a plain string. A `format` is an annotation
unless the consumer asserts it, so an exactly-one `SomeOf` over one renders
`anyOf`: under `oneOf` a value both branches match would be turned away. A
`DefaultTo` accepts any value, so all it carries is its default, as a `default`
annotation, or nothing when the default has no JSON form. Merged beside a `type`
its JSON type does not match, as in `All(str, DefaultTo(5))`, the default is left
out, since 3.0 requires it to satisfy its schema and it could never apply:

```python
from probatio import Datetime, DefaultTo, Email, Schema, to_openapi

to_openapi(Schema(Email()))
# {'type': 'string', 'format': 'email'}
to_openapi(Schema(Datetime("%d/%m/%Y")))
# {'type': 'string'}
to_openapi(Schema(DefaultTo(5)))
# {'default': 5}
```

Going the other way, an OpenAPI Schema object becomes a working validator.
`nullable` is read back too, so a nullable field accepts both `None` and a real
value:

```python
from probatio import from_openapi

document = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "age": {"type": "integer", "nullable": True},
    },
    "required": ["name"],
}
schema = from_openapi(document)
schema({"name": "Ada", "age": None})  # {'name': 'Ada', 'age': None}
schema({"name": "Ada", "age": 37})  # {'name': 'Ada', 'age': 37}
```

A document read back with `from_json_schema` or `from_openapi` goes out again
through `to_openapi` with its keywords, as it does through `to_json_schema`. A
keyword without a `type` keeps constraining only its own type, so the `pattern`
below still lets a number through. OpenAPI 3.0 has no `const`, so there it is a
one-member `enum`:

```python
from probatio import from_json_schema, to_openapi

schema = from_json_schema({"pattern": "^[a-z]+$", "not": {"const": 0.5}})
to_openapi(schema, openapi_version="3.1.0")
# {'not': {'const': 0.5}, 'pattern': '^[a-z]+$'}
to_openapi(schema)
# {'not': {'type': 'number', 'enum': [0.5]}, 'pattern': '^[a-z]+$'}
```

That enum carries the type of its members, as voluptuous-openapi does, and on
3.0 `type: integer` does not take `0.0` where `const: 0` (and `In([0])`) does.
So a `not` over an integer enum would let `0.0` through, and widens to open
instead, which `strict=True` refuses. An exactly-one `SomeOf` over one, like
`SomeOf([In([2]), float], min_valid=1, max_valid=1)`, renders `anyOf` on 3.0 for
the same reason. On 3.1 `integer` takes `2.0`, and both stay as they are.

3.0 has no `contains` either, nor its `minContains` and `maxContains`, so a decoded
`contains` is dropped there the way a `Contains` is (see
[strict mode](#strict-mode)).

## The nullable keyword

`nullable` is the visible difference from JSON Schema. A value that also accepts
`None` renders as two branches in JSON Schema, but as a single `nullable: True` in
OpenAPI:

```python
from probatio import Schema, Maybe, to_json_schema, to_openapi

schema = Schema({"nickname": Maybe(str)})
to_json_schema(schema)["properties"]["nickname"]
# {'anyOf': [{'type': 'null'}, {'type': 'string'}]}
to_openapi(schema)["properties"]["nickname"]
# {'type': 'string', 'nullable': True}
```

`to_openapi` defaults to OpenAPI 3.0 (the `nullable` keyword above). Pass
`openapi_version="3.1.0"` for 3.1, which drops `nullable` and expresses
nullability the JSON Schema way instead, as an `anyOf` with a `{"type": "null"}`
branch. Those two spellings, `"3.0"` and `"3.1.0"`, are the only ones accepted
(they match voluptuous-openapi's `OpenApiVersion` values); anything else, `"3.1"`
included, raises `ValueError` rather than quietly rendering as one of them.

OpenAPI 3.0 also requires `items` beside every `type: array`, so on 3.0 an array
that says nothing of its items (an empty list, a `Length` branch, a `Unique`)
carries `items: {}`, any item, which is what it already meant. 3.1 is JSON
Schema, where an array without `items` takes any item, and leaves it out.

The split reaches further than the keyword. A leading `EnsureList` offers the
forms it wraps beside the list, and its null form follows the version: a branch
on 3.1, the flag on 3.0. Where the scalar form would have to say "not null",
which 3.0 has no way to spell, the whole rendering widens rather than writing a
branch that admits one value too many, which is the direction the contract
allows, where leaving it out would reject input the schema accepts. So 3.0 gets
the branch with the array exclusion it can spell and without the null one it
cannot, a shade wider than the schema, and `strict=True` refuses it on the
grounds that it is not exact. A nullable item with a named type
needs neither: the lone value is never the null half, so dropping the flag says
the rest exactly.

Beside other branches on 3.0 the flag becomes a branch of its own, and the only
shape 3.0 has for one is a nullable object, which lets every object through as
well. The document is wider than the schema from there on, so `strict=True`
reports it. Alone on the array the flag is exact, an array or null and nothing
else, and strict has nothing to say.

## Group constraints across versions

The `Inclusive` (all-or-none) and `Exclusive` (at most one, or exactly one when
required) dict-group markers render as object-level constraints, and one of them
splits on version. `Exclusive` uses `oneOf`/`not`, which both OpenAPI versions
have. `Inclusive` maps to `dependentRequired`, which only OpenAPI 3.1 has:

```python
from probatio import Schema, Inclusive, to_openapi

schema = Schema({Inclusive("lat", "coords"): float, Inclusive("lon", "coords"): float})
to_openapi(schema, openapi_version="3.1.0")["dependentRequired"]
# {'lat': ['lon'], 'lon': ['lat']}
```

OpenAPI 3.0 has no `dependentRequired` (and silently ignores it), so there the
same all-or-none is spelled with the keywords 3.0 does have, an `allOf` entry that
accepts every member present or none present and rejects any partial combination.
The 3.1 `dependentRequired` decodes back to an `Inclusive` group through
`from_openapi`; the 3.0 form round-trips by behavior, not back to the marker.

The same object-level constraints come from the key-presence validators, which
sit beside the mapping rather than on one of its keys. `AtLeastOne` renders as
`anyOf` over the per-key `required`, `ExactlyOne` as `oneOf`, `AtMostOne` as the
`not` over the pairs, and `AllOrNone` splits on version exactly as `Inclusive`
does:

```python
from probatio import AllOrNone, AtLeastOne, All, Optional, Schema, to_openapi

base = Schema({Optional("a"): str, Optional("b"): str})

to_openapi(Schema(All(AtLeastOne("a", "b"), base)))["anyOf"]
# [{'required': ['a']}, {'required': ['b']}]

all_or_none = to_openapi(
    Schema(All(AllOrNone("a", "b"), base)), openapi_version="3.1.0"
)
all_or_none["dependentRequired"]
# {'a': ['b'], 'b': ['a']}
```

The rules that make one key depend on another render too. `RequiredWith` is
`dependentRequired` where that exists, and the rest are written as an implication,
`anyOf: [{not: trigger}, {required: ...}]`, rather than `if`/`then`: OpenAPI 3.0
has the first keyword and not the second, so one shape serves both versions. On
3.1, `from_openapi` reads a `dependentRequired` entry that is no all-or-none
group back as a `RequiredWith`, so that round trip settles; the 3.0 implication
round-trips by behavior.

```python
from probatio import All, Optional, RequiredWithout, Schema, to_openapi

base = Schema({Optional("cert"): str, Optional("cert_path"): str})

to_openapi(Schema(All(RequiredWithout("cert", "cert_path"), base)))["anyOf"]
# [{'required': ['cert']}, {'required': ['cert_path']}]
```

Two things leave a rule out. A key that is not a plain string has no spelling in
either document. So does a `RequiredIf` whose compared value JSON cannot hold, or
holds differently: `(1, 2)` would render as `[1, 2]`, which the tuple never
equals, so emitting it would make the document fire where Probatio does not.
Either way the rule widens, which `strict=True` reports.

A group member does not have to be a literal key. `Inclusive(Any("hours",
"minutes"), "d")` is one member that either name satisfies, and the rule is the
usual all-or-none: that member and every other member of the group are either all
present or all absent. `dependentRequired` cannot express it, having no way to say
"if this name is present then at least one of those", so on 3.1 a group holding
such a member renders under `allOf` instead, at the cost of not decoding back to
the marker.

A rule is only written for a key that certainly receives the names it lists.
Several things can take a name first: a literal key, an `Alias` under any of its
accepted names, another `Any` listing the same one, or a variable key such as
`{str: ...}`, which matches anything. Rather than model that precedence, the
codecs leave the rule out whenever a name is not provably theirs, so the document
stays a superset of what Probatio validates rather than contradicting it. The
properties are emitted either way, and `Extra` never competes, being the catch-all
for names nothing else matched. Under `strict=True` the dropped rule raises
instead, like any other widening.

## Strict mode

Like `to_json_schema`, `to_openapi`
[describes the values to send](/guides/json-schema/#what-the-document-describes),
which for a validator that converts, or takes a second spelling of a value, is
not every input it takes. That aside, a
construct with no OpenAPI form widens to an open schema (`{}`) by default, so the
emitted document stays a superset of what Probatio validates. Pass
`strict=True` to raise `SchemaError` instead, so a lossy conversion is caught
rather than silently accepted, the same as [`to_json_schema`](/guides/json-schema/#widening-the-encoder-and-overriding-it):

<!-- verify: raises SchemaError -->

```python
from probatio import Schema, In, to_openapi

to_openapi(Schema(In([b"raw"])), strict=True)
```

A faithfully open construct is not a loss, so it passes `strict=True`: `object` is
the empty schema, and a bare `dict` is an open object.

A version-specific drop is a loss like any other. OpenAPI 3.0 has neither
`contains` nor `prefixItems` and misreads both, so a `Contains` renders as a
plain array there and an `ExactSequence` keeps only the length it pins. A
decoded `prefixItems` with a tail keeps only its `minItems` and `maxItems`. The
document accepts what the schema rejects either way, so `strict=True` reports it
rather than handing back the looser array without a word. An empty
`ExactSequence` is the exception: it has no position to lose (and
`prefixItems` cannot be empty), so on both versions the length keywords say all
of it.

A mapping key that matches by shape goes the same way. On 3.1 it renders as
`propertyNames`, under the rules `to_json_schema` follows: only where every
name reaches the key, so not beside a declared property and not on an open
mapping. OpenAPI 3.0 has no `propertyNames`, so there the key constraint is
dropped and `strict=True` reports it. A key that takes every name, such as
`str` or `Extra`, constrains nothing and passes on both versions.

```python
from probatio import Match, Schema, to_openapi

to_openapi(Schema({Match(r"^x-"): str}), openapi_version="3.1.0")
# {'type': 'object', 'additionalProperties': {'type': 'string'}, 'propertyNames': {'type': 'string', 'pattern': '^x-'}}
```

## Customizing the output

`to_openapi` takes a `custom_serializer` hook, the same one `to_field_list` uses, to
override how individual nodes render. It is documented with the field-list codec
in [Field lists](/guides/field-lists/#a-custom-serializer-hook), since both codecs
share it.

## Shared with JSON Schema

Everything else is the JSON Schema codec:

- The [supported keywords](/guides/json-schema/#supported-keywords) and how each
  validator maps to them.
- The round trip is [not lossless](/guides/json-schema/#both-directions); treat it
  as "the validatable shape survives".
- `from_openapi` treats its input as [untrusted](/guides/json-schema/#untrusted-input-is-the-default-assumption):
  a catastrophic `pattern` or a pathologically deep document is refused with
  `SchemaError`, not a hang or a crash.
