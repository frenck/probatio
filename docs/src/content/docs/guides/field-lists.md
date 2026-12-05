---
title: Field lists
description: Render a Probatio schema as the flat field list config frontends and tool exporters consume.
---

Some tools do not want a schema document, they want a flat list of fields to
render as a form. `to_field_list(schema)` produces exactly that. It is exported from
the top level: `from probatio import to_field_list`.

Unlike [JSON Schema](/guides/json-schema/) and [OpenAPI](/guides/openapi/), this is
not a published standard. It is the shape
[voluptuous-serialize](https://github.com/home-assistant-libs/voluptuous-serialize)
emits, an internal format from the Home Assistant ecosystem, where the config-flow
frontend turns a schema into a form. Probatio matches it so anything built against
voluptuous-serialize keeps working on a Probatio schema, apart from [a few
deliberate differences](#where-probatio-differs). That is who this codec is for:
Home Assistant and the libraries around it. If you are not in that world, reach for
JSON Schema or OpenAPI instead.

## The field list

A mapping becomes a list of field dicts, one per key, carrying the type, the name,
and whether it is required:

```python
from probatio import Schema, Required, Optional, In, to_field_list

schema = Schema(
    {
        Required("name"): str,
        Optional("port", default=8080): int,
        Required("mode"): In(["auto", "manual"]),
    }
)
to_field_list(schema)
# [{'type': 'string', 'name': 'name', 'required': True}, {'type': 'integer', 'name': 'port', 'required': False, 'optional': True, 'default': 8080}, {'type': 'select', 'options': [('auto', 'auto'), ('manual', 'manual')], 'name': 'mode', 'required': True}]
```

Each field carries what the frontend needs to render it: the `type`, the `name`,
`required` (a bare key follows the schema's `required=` setting), an `optional`
flag (`inclusive` or `exclusive` instead for those markers) and a `default` when
present, and bounds (such as
`valueMin`/`valueMax` for a `Range`) where the validator implies them. An
`In(...)` becomes a `select` field with its `options` as (value, label) pairs,
which is how a config-flow form renders a dropdown; pass `In` a mapping to give
each value its own label.

A shape with no field form makes `to_field_list` raise `ValueError`, the way
voluptuous-serialize does. The field list column of [Codec
coverage](/reference/codec-coverage/) says, for every building block, whether it
renders, comes back empty, or raises.

## Where Probatio differs

Four places, each where voluptuous-serialize would raise and take down the whole
form, or advertise a field the schema then rejects.

A `Match` is the first. voluptuous-serialize raises on one, which hurts most
where the regex is a detail of a field the rest of the schema already described:

```python
from probatio import All, Match, Required, Schema, to_field_list

schema = Schema({Required("pin"): All(str, Match(r"^\d{6}$"))})
to_field_list(schema)
# [{'type': 'string', 'name': 'pin', 'required': True}]
```

A text regex only ever accepts a string, so Probatio says `string` and moves on.
The pattern itself is dropped: the field list has no key to carry one. Use
[JSON Schema](/guides/json-schema/) or [OpenAPI](/guides/openapi/) if you need the
pattern to survive; both emit it. A `bytes` pattern is the exception. It rejects
every string a form can submit, so it still raises rather than describing a field
nothing typed into it could satisfy.

Nullability is the second: `Any(X, None)` renders as a nullable field, where
voluptuous-serialize only recognizes the shape when `None` comes first. Both
orders mean the same thing, so both serialize.

An `Any` of other alternatives is the third. A field has one type, so an `Any`
can only become one when its alternatives all render the same field, or are all
choices from a list (constants and `In`), which together make one `select`.
voluptuous-serialize raises on any such `Any`. Probatio renders the shared
field, the `select`, or, for any other mix (`Any(int, str)` say, or an
alternative with no field form at all), the open field, which accepts any value,
rather than picking one alternative and turning the others away. A `None`
alternative, or a nested `Maybe`, still admits null:

```python
from probatio import Any, In, Schema, to_field_list

to_field_list(Schema({"mode": Any(In(["auto", "manual"]), "off")}))
# [{'type': 'select', 'options': [('auto', 'auto'), ('manual', 'manual'), ('off', 'off')], 'name': 'mode', 'required': False}]
to_field_list(Schema({"port": Any(int, str)}))
# [{'name': 'port', 'required': False}]
```

Bounds inside an `All` are the fourth. Every member of an `All` has to accept the
value, so repeated bounds intersect: the narrowest lower bound and the narrowest
upper bound reach the field, in whatever order the members are written.
voluptuous-serialize merges members with `dict.update`, so there the last one
wins and a wider bound can overwrite a narrower one:

```python
from probatio import All, Length, NonEmpty, Range, Schema, to_field_list

to_field_list(Schema(All(Length(min=5), NonEmpty())))
# {'lengthMin': 5}                  the oracle says lengthMin 1

to_field_list(Schema(All(Range(min=5), Range(min=1))))
# {'valueMin': 5}                   the oracle says valueMin 1
```

A field that advertises a bound the schema rejects sends the user back a form
error for a value the form invited, which is why Probatio narrows instead.

`Clamp` is the exception, because it bends a value into range rather than
rejecting it. Its bounds describe what comes out, not what may be submitted, so
a `Clamp` replaces the bounds it follows instead of narrowing them, exactly as
the oracle does.

## A custom-serializer hook

`to_field_list` takes the same `custom_serializer` hook as the other encoders,
called first for each node: return a dict to render that node yourself, or
`UNSUPPORTED` to leave it to the default. The [JSON Schema
guide](/guides/json-schema/#overriding-a-node) has the details. Here a `Port`
renders as a dedicated `port` field type instead of the default bounded
integer:

```python
from probatio import Schema, Required, Port, to_field_list, UNSUPPORTED


def render_port(node):
    if isinstance(node, Port):
        return {"type": "port"}
    return UNSUPPORTED


schema = Schema({Required("host"): str, Required("port"): Port()})
to_field_list(schema, custom_serializer=render_port)
# [{'type': 'string', 'name': 'host', 'required': True}, {'type': 'port', 'name': 'port', 'required': True}]
```

The hook overrides the value part only; `to_field_list` still adds the key facets
(`name`, `required`, `default`) around whatever the hook returns.

A callable you wrote yourself can skip the hook and describe itself with
[`__probatio_encode_as__`](/guides/json-schema/#describing-a-callable): the field
list renders the schema it holds in its place, and so do the other encoders.
