---
title: OpenAPI
description: Render a Probatio schema as an OpenAPI Schema object, build one back, and handle nullable.
---

OpenAPI Schema objects are JSON Schema with a few rules of their own.
`to_openapi` and `from_openapi` are the OpenAPI pair, exported from the top
level. Read [JSON Schema](/guides/json-schema/) first: the contract, strict
mode, the `custom_serializer` hook, how a schema renders, and everything about
decoding live there, and hold here too. So does
[`__probatio_encode_as__`](/guides/json-schema/#describing-a-callable), the way a
callable describes itself to the encoders. `from_openapi` is the JSON Schema
decoder plus the `nullable` keyword. This page covers what OpenAPI adds: two
versions, the things 3.0 cannot say, and the places `to_openapi` renders the
way [voluptuous-openapi](https://github.com/home-assistant-libs/voluptuous-openapi)
does rather than the way `to_json_schema` does. The [codec
coverage](/reference/codec-coverage/) page shows both OpenAPI versions for every
building block.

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
below still lets a number through:

```python
from probatio import from_json_schema, to_openapi

schema = from_json_schema({"pattern": "^[a-z]+$", "not": {"const": 0.5}})
to_openapi(schema, openapi_version="3.1.0")
# {'not': {'const': 0.5}, 'pattern': '^[a-z]+$'}
to_openapi(schema)
# {'not': {'type': 'number', 'enum': [0.5]}, 'pattern': '^[a-z]+$'}
```

## Versions and nullable

`to_openapi` defaults to OpenAPI 3.0. Pass `openapi_version="3.1.0"` for 3.1.
Those two spellings, `"3.0"` and `"3.1.0"`, are the only ones accepted (they
match voluptuous-openapi's `OpenApiVersion` values); anything else, `"3.1"`
included, raises `ValueError` rather than quietly rendering as one of them.

`nullable` is the visible difference. A value of one type that also accepts
`None` renders as a single `nullable: True` on 3.0, and as a `{"type": "null"}`
branch on 3.1, the JSON Schema way. Null beside several branches is different on
3.0; see [what 3.0 cannot say](#what-30-cannot-say).

```python
from probatio import Schema, Maybe, to_openapi

schema = Schema({"nickname": Maybe(str)})
to_openapi(schema)["properties"]["nickname"]
# {'type': 'string', 'nullable': True}
to_openapi(schema, openapi_version="3.1.0")["properties"]["nickname"]
# {'anyOf': [{'type': 'null'}, {'type': 'string'}]}
```

OpenAPI 3.0 also requires `items` beside every `type: array`, so on 3.0 an array
that says nothing of its items (an empty list, a `Length` branch, a `Unique`)
carries `items: {}`, any item, which is what it already meant. 3.1 is JSON
Schema, where an array without `items` takes any item, and leaves it out.

## What 3.0 cannot say

OpenAPI 3.0 lacks a handful of keywords JSON Schema and 3.1 have. Where one is
missing, `to_openapi` spells the constraint with keywords 3.0 does have, or
widens. Strict refuses each widening below, with one exception: null.

- **No `type: null`.** The flag needs a type to sit on. Where null stands alone,
  as a bare `None`, or as a branch of its own beside others, as in
  `Any(int, str, None)`, the only 3.0 shape for it is voluptuous-openapi's
  nullable object, which lets every object through as well:
  `{"type": "object", "nullable": true, "description": "Must be null"}`. Strict
  lets this one pass, except under a leading `EnsureList` (below); the
  [coverage page](/reference/codec-coverage/) shows the rows it widens.
- **No `const`.** A constant is a one-member `enum`, which carries the type of
  its members, as voluptuous-openapi does. On 3.0 `type: integer` does not take
  `0.0` where `const: 0` does, so a `not` over an integer enum would let `0.0`
  through, and widens to open instead. An exactly-one `SomeOf` over one, like
  `SomeOf([In([2]), float], min_valid=1, max_valid=1)`, renders `anyOf` for the
  same reason. A decoded `{"type": "integer"}` takes `2.0`, as JSON Schema reads
  `integer`, so it narrows the same way on 3.0: it keeps `type: integer`, strict
  included, and a `not` or `oneOf` over it widens. On 3.1 `integer` takes `2.0`,
  and all of these stay as they are.
- **No `contains`**, nor `minContains` and `maxContains`. A `Contains` renders as
  a plain array, and a decoded `contains` is dropped.
- **No `prefixItems`.** An `ExactSequence` keeps only the length it pins, and a
  decoded `prefixItems` with a tail keeps only its `minItems` and `maxItems`. An
  empty `ExactSequence` has no position to lose, so the length keywords say all
  of it, on both versions. On 3.1 a nonempty `ExactSequence` renders
  `prefixItems` with `items: false` but, unlike `to_json_schema`, no
  `minItems`/`maxItems`, so a shorter array passes and strict does not notice.
  That is a known bug. A decoded `prefixItems` keeps its bounds.
- **No `propertyNames`.** A key that matches by shape is dropped, so the object
  takes any name. On 3.1 it renders as `propertyNames`, under the [JSON Schema
  rules](/guides/json-schema/#property-names). A key that takes every name, such
  as `str` or `Extra`, constrains nothing and passes on both versions.
- **Nothing beside a `$ref`.** 3.0 ignores every keyword next to a reference.
  A keyword that constrains moves into an `allOf` with the reference, where it
  holds. An annotation, such as `description` or the `writeOnly` of a `Secret`,
  stays beside that `allOf`, where a reader sees it. A nullable reference
  becomes an `anyOf` of the reference and the null above, since the flag would
  be ignored too.
- **No `dependentRequired`** (3.0 silently ignores it). An `Inclusive` group and
  an `AllOrNone` become an `allOf` that accepts every member present or none,
  and a `RequiredWith` the implication `RequiredWithout` uses. These are exact,
  and decode back by behavior rather than to the marker. On 3.1,
  `dependentRequired` decodes back to the `Inclusive` group or `RequiredWith`.

```python
from probatio import Schema, Inclusive, to_openapi

schema = Schema({Inclusive("lat", "coords"): float, Inclusive("lon", "coords"): float})
to_openapi(schema, openapi_version="3.1.0")["dependentRequired"]
# {'lat': ['lon'], 'lon': ['lat']}
```

A leading `EnsureList` offers the forms it wraps beside the list, null among
them, and `EnsureList(item)` renders as `All(EnsureList(), [item])` does. On 3.1 that is a `{"type": "null"}` branch. On 3.0 it is the nullable
object above, as a branch of its own, and here strict refuses it. Where the scalar
form would have to say "not null", which 3.0 has no way to spell, the whole
rendering widens rather than writing a branch that admits one value too many, so
3.0 gets the branch with the array exclusion it can spell and without the null
one it cannot, and strict refuses it. A nullable item with a named type needs
neither: the lone value is never the null half, so dropping the flag says the
rest exactly.

## Where to_openapi follows voluptuous-openapi

`to_openapi` stands in for voluptuous-openapi's `convert`, so where that
renders a construct in a way the contract allows, `to_openapi` keeps it, even
where `to_json_schema` says more:

- A normalizer like `Lower`, `Upper`, `Strip` or `Title` renders as a custom
  `format` (`{"format": "lower"}`), where `to_json_schema` says `string`.
- An uncalled `Email`, `Url` or `FqdnUrl` keeps its untyped `format` (`email`,
  `url`). Called, as `Email()`, it is a string with `format: email` or `uri`,
  the same as `to_json_schema`.
- A plain callable with a type hint on its first parameter renders that type,
  which the callable does not enforce; `to_json_schema` renders it open. That is
  the `parameter-hint` narrowing.
- `Boolean()` is open, where `to_json_schema` says `boolean`.
- `set` and `tuple` render as arrays, where `to_json_schema` renders them open.
- `Equal` and `In` render a typed `enum` on 3.1 too, not `const`.

Where voluptuous-openapi rejects values the schema accepts, or says less than
it could, `to_openapi` does not follow it. A closed object emits `additionalProperties: false`, which
voluptuous-openapi leaves out. An `ALLOW_EXTRA` object emits
`additionalProperties: true`, and a `REMOVE_EXTRA` object omits the keyword (it
accepts extra keys but strips them, so the wire shape is open). A callable
`extra` renders like `ALLOW_EXTRA`, a widening strict refuses. A value that
accepts anything (`object`, a callable without a type hint) renders as `{}`,
where voluptuous-openapi gives `object` a JSON object and any other untyped
property `type: string`. A bound with no type beside it (`Range`, `Clamp`,
`MultipleOf`) is typed `number` wherever it renders, where voluptuous-openapi
types it only inside a property.
An enum is typed only when every member shares one scalar type, so `In([1,
"x"])` and `In([[1, 2], [3]])` stay untyped, and the enum under a `NotIn`'s `not`
is never typed, since there a type only shrinks what is excluded. An empty `In`
accepts nothing, and 3.0 wants at least one enum member, so there it renders
`{"not": {}}`. `NonEmpty`, `DefaultTo`, the format factories and a custom date
format render as they do in [JSON
Schema](/guides/json-schema/#formats-and-defaults).

## Recursion and components

A `Self` bound to the whole schema renders as `{"$ref": "#"}`, as in JSON
Schema. Anything else that needs a definition has no place in a Schema object
on its own: a `Self` bound to a nested scope, and a `$ref` read back by
`from_json_schema` or `from_openapi`. In an OpenAPI document definitions live
under `components/schemas`, so hand `to_openapi` that Components Object with
`components=` and it puts them there. Without it, both render open (`{}`) and
strict refuses them. For a `$ref` the error says which one:

<!-- verify: raises SchemaError -->

```python
from probatio import from_json_schema, to_openapi

schema = from_json_schema(
    {
        "type": "array",
        "items": {"$ref": "#/$defs/tag"},
        "$defs": {"tag": {"type": "string"}},
    }
)
to_openapi(schema, strict=True)
```

`from_openapi` takes the same argument the other way: a pointer to
`#/components/schemas/<name>` resolves against it, from the schema and from
inside another component alike. Every other local pointer still resolves
against the schema. The components are read like the schema, untrusted, with
the same depth and pattern guards, and only the ones the schema reaches are
read at all. A pointer to a component that is not there raises `SchemaError`.

```python
from probatio import from_openapi, to_openapi

components = {
    "schemas": {
        "Category": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "children": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/Category"},
                },
            },
            "required": ["name"],
        },
    },
}
schema = from_openapi({"$ref": "#/components/schemas/Category"}, components=components)
schema({"name": "tools", "children": [{"name": "saws"}]})
# {'name': 'tools', 'children': [{'name': 'saws'}]}

written = {}
to_openapi(schema, components=written)
# {'$ref': '#/components/schemas/Category'}
written["schemas"]["Category"]["properties"]["children"]
# {'type': 'array', 'items': {'$ref': '#/components/schemas/Category'}}
```

Each target is written once and referenced from every place that uses it. A
decoded reference keeps the name it had, and a nested `Self` gets a generated
one (`schema1`, `schema2`). So does a decoded name a Components Object cannot
hold: it takes letters, digits, `.`, `_` and `-` only. An entry the Components
Object already holds is never replaced. One that is the same as the definition
is reused, so many schemas can share one Components Object, encoded one after
the other. One that differs makes the new definition take a name of its own,
with a numeric suffix (`Category_2`), and the next call reuses that one.
Encoding the same schema again changes nothing. The Components Object is only
written to when the call succeeds.

```python
to_openapi(schema, components=written)
# {'$ref': '#/components/schemas/Category'}
list(written["schemas"])
# ['Category']
```

With components, `#` would point at the OpenAPI document rather than at the
schema, so a `Self` bound to the whole schema hoists the schema itself. What
comes back is the reference to it:

```python
from probatio import Optional, Schema, Self, to_openapi

tree = Schema({"value": int, Optional("children"): [Self]})
to_openapi(tree)["properties"]["children"]
# {'type': 'array', 'items': {'$ref': '#'}}

written = {}
to_openapi(tree, components=written)
# {'$ref': '#/components/schemas/schema1'}
written["schemas"]["schema1"]["properties"]["children"]
# {'type': 'array', 'items': {'$ref': '#/components/schemas/schema1'}}
```

A definition nothing refers to by the end, because the construct around its
reference widened after all, is left out, as [in JSON
Schema](/guides/json-schema/#definitions-self-and-ref).

## Strict mode

Strict mode works as it does for
[`to_json_schema`](/guides/json-schema/#strict-mode): a construct with no
OpenAPI form widens to `{}` by default, and `strict=True` raises `SchemaError`
instead. A faithfully open construct is not a loss, so it passes: `object` is
the empty schema, and a bare `dict` an open object.

<!-- verify: raises SchemaError -->

```python
from probatio import Schema, In, to_openapi

to_openapi(Schema(In([b"raw"])), strict=True)
```

The [codec coverage](/reference/codec-coverage/) page marks every row strict
refuses, for each version.
