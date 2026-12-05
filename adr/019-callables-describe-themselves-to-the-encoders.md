# ADR-019: Callables describe themselves to the encoders

**Date**: 2026-12-05
**Status**: Accepted

**Context**: A plain callable is a black box to every encoder. `to_json_schema`
and `to_openapi` render it as an open `{}` (and `strict=True` raises),
`to_field_list` raises `ValueError`. The only ways out were a `custom_serializer`
passed on every call, or subclassing a built-in validator so the encoder
recognizes the class. The first puts the knowledge with the consumer, so every
consumer repeats it: Home Assistant carries two serializers that special-case the
same `cv.string` and `cv.boolean` by identity. The second closed when a subclass
with its own `__call__` started to render open. The author of a validator knows
what it validates to and had no way to say so once. `__probatio_json_format__`
already did this for a single keyword.

**Options considered**:

1. **Leave it.** Document `custom_serializer` better. Every consumer keeps
   declaring the same callables over again.
2. **A hook per format returning a dict** (`__probatio_json_schema__`, the way
   pydantic's `__get_pydantic_json_schema__` works). The author has to know both
   OpenAPI versions, the JSON Schema dialect and the field-list vocabulary, the
   output bypasses strict mode, and it does not merge with its neighbors in an
   `All`, a `Maybe` or a mapping.
3. **One hook holding a Probatio schema.** The author speaks Probatio, which they
   already do, and each encoder applies its own rules.
4. **Option 3 plus a raw dict escape.** That is what `custom_serializer` is for.
   Two ways to write a raw dict is one too many.

**Decision**: Option 3, as `__probatio_encode_as__`.

- A callable (function, closure, instance, or class) may carry it. Its value is a
  schema only: anything `Schema()` accepts. A dict is a dict _schema_, rendered as
  an object like anywhere else. `None` means no description.
- An encoder that meets the node renders the held schema instead, exactly as if
  it were written in that place: the same document, the same strict refusals,
  the same merging in an `All`. A differential test pins this for every encoder
  and mode over a grid of descriptions and places.
- All three encoders honor it: `to_json_schema`, `to_openapi` (3.0 and 3.1) and
  `to_field_list`. The field list is where Home Assistant is forced into a
  serializer today.
- Precedence: a `custom_serializer` runs first on the node itself and wins; the
  consumer always gets the last word. Then the description. Then everything read
  off the node itself, `__probatio_json_format__` and the class tables included.
  So a subclass with its own `__call__` that carries a description renders it.
- On a class used as a schema, only a value in the namespace of the class or a
  base counts (no metaclass), and a `property` there is ignored: it is for the
  instances.
- No new top-level name. A decorator can come later if people ask.

**Consequences**:

- The contract is the one every encoder already works to: a description says
  what the callable validates to. Nothing checks it at runtime, so a wrong
  description gives a wrong document, as a wrong `custom_serializer` answer does.
- Strict mode stays honest: the description goes through the encoder, so one
  holding something with no form is refused.
- A description that holds its own node, directly or through a cycle, renders
  that inner node as the opaque callable it is. Each encoder call keeps the set
  of nodes being described, and reads each node's hook once, so a `property`
  that builds a schema runs once per call.
- Validation, compiled schemas, code generation and the decoders never read the
  attribute; the hot path is untouched. The encoders pay one cached `getattr`
  per node.
- `custom_serializer` stays, for what a schema cannot say (a field-list type of
  the consumer's own) and for a consumer who wants another rendering.
