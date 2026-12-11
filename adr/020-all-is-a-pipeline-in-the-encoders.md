# ADR-020: `All` is a pipeline in the encoders

**Date**: 2026-12-11
**Status**: Accepted

**Context**: The encoders rendered an `All` as the intersection of its parts:
every part describes the same value, so their keywords merge, or go into an
`allOf` when they disagree. Validation does not work that way. Each part sees
what the part before it returned. Two faults followed from the gap.

- `All(str, Coerce(int))` rendered `allOf: [string, integer]`, which nothing
  satisfies, while the schema accepts `"8080"`. The same for
  `All(list, Coerce(dict))` and `[("a", 1)]`. A document that rejects valid input
  is the one outcome an encoder must avoid.
- `to_openapi(All(dict))` rendered `{}`, because the merge dropped every open
  object part so that `All(dict, {"a": int})` would not clash on
  `additionalProperties`. Dropped everywhere, it also untyped `All(dict)` and
  `All(dict, Length(min=1))`, and turned `All(dict, int)` into `integer`.
  `to_json_schema` already rendered these right.

The encoders already cut an `All` at a part that drops keys or reshapes a list,
since the parts after it see a value the document never does. A converter is the
same kind of point and was not treated as one.

**Options considered**:

1. **Keep the intersection** and document the gap. It leaves a document that
   rejects what the schema takes.
2. **Render a converter by what it accepts** (`Coerce(int)` as "anything `int()`
   takes"). There is no such JSON type, and the target form is the useful one to
   send. It would also change every `Coerce` first in an `All`, which renders
   right today.
3. **Treat `All` as a pipeline and cut at a converter after another part.**

**Decision**: Option 3.

- The document describes the input: what a client may send that the schema
  accepts.
- A converter renders as its target type. Sending the target form is valid input
  and passes through unchanged. That it also accepts other forms (`"8080"` for
  `Coerce(int)`) is the documented "converts" narrowing.
- A converter that is the first part keeps that rendering, with the parts after
  it: `All(Coerce(int), Range(min=1))` is an integer of at least 1.
- A converter after another part ends what can be described. The parts before it
  render; it and every part after it are left out. That is a widening, reported
  like any other, and `strict=True` refuses it. `All(str, Coerce(int))` is a
  string.
- A converter is a `Coerce`, also inside a `Msg`, first in a nested `All`, or
  reached through a description (ADR-019).
- A part that converts later inside it, like the nested `All(str, Coerce(int))`,
  renders as what it takes and hands on something else. It stays, and the parts
  after it are left out, reported the same way: `All(All(str, Coerce(int)), int)`
  is a string.
- An `Any`, `Union` or `SomeOf` part with a converter in any branch, at any
  depth, hands on a value whose type depends on the branch that passed. First
  in the `All`, it renders and the parts after it are left out, reported:
  `All(Any(Coerce(int), str), int)` is integer or string. After another part,
  a branch that converts first renders its target, not what it takes, so the
  part is left out with the rest: `All(str, Any(Coerce(int), float))` is a
  string. A `Maybe` hands on `None` or what it wraps, so it counts as what it
  wraps: `Maybe(Coerce(int))` first in an `All` keeps its rendering.
  Branches without a converter change nothing.
- A list or mapping part is the same pipeline one level down (2026-12-11).
  Every item of a list runs through its element, and every value of a mapping
  through the value schema of the key that took its name, so a part with a
  converter there converts first or later as that element or value does:
  `All([str], [Coerce(int)])` is an array of strings, and
  `All({"a": str}, {"a": Coerce(int)})` an object whose `a` is a string, both
  reported. `All([Coerce(int)], [int])` keeps its array of integers. A list of
  several elements tries them in turn, so it counts as an `Any` of them. A
  key that converts the name may make two names one, so a mapping with one
  is cut after, whatever comes next. Nested containers follow the same rule.
  Where the rule cuts, the parts after are left out whole, even one like
  `Length` that the per-item view would keep, so
  `All(list, [Coerce(int)], Length(min=1))` is a plain array. Precise where
  each item or value runs through one schema, conservative everywhere else.
- A part that rendered as nothing describes nothing a converter could
  contradict. A converter after only such parts, like an unknown callable
  taken to hand on what it got, still describes the input, so nothing is cut:
  Home Assistant's `All(cv.ensure_list, [vol.Coerce(int)])` stays an array of
  integers. What counts is what came before, not where the converter sits. A
  nested `All` that sees a value the enclosing one already described counts
  that as a part before it, through a `Msg`, a `Maybe` or the branches of an
  `Any`: `All(str, All(Length(), Coerce(int)))` accepts `"8080"`, so it is a
  string, reported, while `All(Length(), Coerce(int))` alone stays an integer.
  The items and values of a container count the same way: once a part may
  have said something about them, a later part whose items convert is cut, so
  `All([str], [All(All(), Coerce(int))])` is an array of strings. Only types,
  bounds and plain callables are taken to say nothing about them.
- The value of a `Forbidden` key is never validated, so a converter there
  changes nothing: `All(dict, {Forbidden("x"): Coerce(int)})` is cut nowhere.
- A `custom_serializer` answer for a converter, or for any node on the way to
  it (the `Msg` around it, the `All` holding it), is the caller's rendering of
  what it does, so it stays and nothing is cut. The encoders ask about those
  nodes before rendering the part and keep the answers for it, so the
  serializer still sees each node once.
- Any other callable is taken to hand on the value it got. Home Assistant's
  `cv.string` stays a part like `str`; the pipeline is not cut at it.
- A `SomeOf` that needs every branch to pass is the same pipeline, and is cut the
  same way, claims included.
- An open object part in `to_openapi` is absorbed only when another part is an
  object itself. Elsewhere it types the merge: `All(dict)` is the open object,
  and `All(dict, int)` an `allOf` nothing satisfies, as nothing is both.

**Consequences**:

- No `All` renders narrower than validation because of a converter after
  another part. The price is a wider document where one used to reject
  everything, and it is reported.
- `to_openapi(All(dict, int))` no longer matches voluptuous-openapi, which
  renders `integer` and so accepts the `1` the schema rejects. Recorded as an
  intentional deviation in the oracle tests.
- A parameterized alias such as `dict[str, int]` also converts when the engine
  calls it (`[("a", 1)]` becomes a dict), but it is not a converter here. It
  renders the type the author declared, wherever it stands (the "declared-type"
  narrowing), and cutting at it would drop that declaration from shapes like
  `All(dict, dict[str, int])`.
- Other validators that change the value (`Clamp`, `Boolean`, `Lower`) are not
  converters under this rule, and render as they did. Widening the rule to them
  is a later decision, made on its own evidence.
