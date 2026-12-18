---
title: voluptuous compatibility
description: A name-by-name map of voluptuous's public API and its status in Probatio, including the few intentional deviations.
---

The drop-in promise is the point of Probatio. This page makes it checkable. Below
is voluptuous's meaningful public surface, name by name, with its status in
Probatio and a short note. Every name in voluptuous 0.16.0's public surface was
checked against Probatio with `hasattr(probatio, name)`, not from memory.

The status column uses three values:

- **Supported**: same name, same behavior.
- **Supported, with deviation**: present and compatible, but Probatio behaves
  differently in one documented way. Each one is a deliberate improvement.
- **Not mirrored**: Probatio does not expose this name. For everything on this
  page that is "not mirrored", the reason is that the name is not part of
  voluptuous's intended public API. See [What Probatio does not
  mirror](#what-probatio-does-not-mirror).

For the narrative version, read [Migrating from
voluptuous](/getting-started/migrating-from-voluptuous/) and
[Compatibility](/getting-started/compatibility/).

## Schema and constants

| Name              | Status    | Notes                                                             |
| ----------------- | --------- | ----------------------------------------------------------------- |
| `Schema`          | Supported | Same calling convention, including positional `required`/`extra`. |
| `Schemable`       | Supported | The type alias for anything `Schema` accepts.                     |
| `ALLOW_EXTRA`     | Supported | Extra-key policy constant.                                        |
| `PREVENT_EXTRA`   | Supported | The default extra-key policy.                                     |
| `REMOVE_EXTRA`    | Supported | Extra-key policy constant.                                        |
| `UNDEFINED`       | Supported | The "no value" sentinel for marker defaults.                      |
| `Undefined`       | Supported | The type of `UNDEFINED`.                                          |
| `default_factory` | Supported | Wraps a callable as a marker default factory.                     |

## Markers

| Name        | Status                    | Notes                                                                                                 |
| ----------- | ------------------------- | ----------------------------------------------------------------------------------------------------- |
| `Marker`    | Supported                 | Base class for all markers.                                                                           |
| `Required`  | Supported                 | The key must be present.                                                                              |
| `Optional`  | Supported                 | The key may be present; `default` fills it in.                                                        |
| `Remove`    | Supported                 | Drop matching keys from the output.                                                                   |
| `Extra`     | Supported                 | The catch-all key.                                                                                    |
| `Inclusive` | Supported, with deviation | Keys in a group appear together or not at all. See [Intentional deviations](#intentional-deviations). |
| `Exclusive` | Supported, with deviation | At most one key from a group. See [Intentional deviations](#intentional-deviations).                  |
| `Self`      | Supported, with deviation | Recursive schema reference. See [Intentional deviations](#intentional-deviations).                    |

## Combinators

| Name     | Status    | Notes                                                       |
| -------- | --------- | ----------------------------------------------------------- |
| `All`    | Supported | Every validator must pass, output feeding the next.         |
| `Any`    | Supported | First accepting validator wins.                             |
| `And`    | Supported | Alias of `All`.                                             |
| `Or`     | Supported | Alias of `Any`.                                             |
| `Union`  | Supported | Like `Any`, with an optional `discriminant`.                |
| `Switch` | Supported | Alias of `Union`.                                           |
| `SomeOf` | Supported | Pass between `min_valid` and `max_valid` of the validators. |

## Validators

| Name            | Status    | Notes                                                                          |
| --------------- | --------- | ------------------------------------------------------------------------------ |
| `Coerce`        | Supported | Convert with `type(value)`.                                                    |
| `Boolean`       | Supported | Factory (`Boolean()`), as in voluptuous. Reads truthy/falsy strings as `bool`. |
| `Literal`       | Supported | Require equality with a literal.                                               |
| `Equal`         | Supported | Require equality with a target.                                                |
| `In`            | Supported | Membership in a container.                                                     |
| `NotIn`         | Supported | Non-membership in a container.                                                 |
| `Contains`      | Supported | A collection must contain an item.                                             |
| `Match`         | Supported | Match a regular expression.                                                    |
| `Replace`       | Supported | Replace regex matches in a string.                                             |
| `Range`         | Supported | Numeric bounds, inclusive by default.                                          |
| `Clamp`         | Supported | Pin a value into a range.                                                      |
| `Number`        | Supported | Validate a numeric string, optionally precision and scale.                     |
| `Length`        | Supported | Bound the length of a sized value.                                             |
| `Unique`        | Supported | Require distinct items.                                                        |
| `Set`           | Supported | Convert an iterable into a `set`.                                              |
| `ExactSequence` | Supported | Validate a fixed-length sequence by position.                                  |
| `Unordered`     | Supported | Validate a sequence in any order.                                              |
| `Object`        | Supported | Validate an object's attributes like a mapping.                                |
| `Maybe`         | Supported | Allow `None`, otherwise validate.                                              |
| `Lower`         | Supported | Lowercase transform.                                                           |
| `Upper`         | Supported | Uppercase transform.                                                           |
| `Capitalize`    | Supported | Capitalize transform.                                                          |
| `Title`         | Supported | Title-case transform.                                                          |
| `Strip`         | Supported | Whitespace-strip transform.                                                    |
| `Email`         | Supported | Backtracking-safe email format check.                                          |
| `Url`           | Supported | Backtracking-safe URL format check.                                            |
| `FqdnUrl`       | Supported | URL with a fully qualified domain.                                             |
| `Datetime`      | Supported | Validate a datetime string (default `%Y-%m-%dT%H:%M:%S.%fZ`).                  |
| `Date`          | Supported | Validate a date string (default `%Y-%m-%d`).                                   |
| `IsDir`         | Supported | An existing directory path.                                                    |
| `IsFile`        | Supported | An existing file path.                                                         |
| `PathExists`    | Supported | A path that exists.                                                            |
| `IsTrue`        | Supported | The value must be truthy.                                                      |
| `IsFalse`       | Supported | The value must be falsy.                                                       |
| `DefaultTo`     | Supported | Replace `None` with a default.                                                 |
| `SetTo`         | Supported | Always produce a fixed value.                                                  |
| `Msg`           | Supported | Replace a validator's failure message.                                         |

## Error classes

| Name                   | Status                    | Notes                                                          |
| ---------------------- | ------------------------- | -------------------------------------------------------------- |
| `Error`                | Supported                 | Base for everything Probatio raises.                           |
| `SchemaError`          | Supported                 | The schema definition itself is invalid.                       |
| `Invalid`              | Supported                 | A single validation failure, with a `path`.                    |
| `MultipleInvalid`      | Supported, with deviation | Collects several errors and proxies the first. See note below. |
| `RequiredFieldInvalid` | Supported                 | Semantic subclass of `Invalid`.                                |
| `ObjectInvalid`        | Supported                 | Semantic subclass of `Invalid`.                                |
| `DictInvalid`          | Supported                 | Semantic subclass of `Invalid`.                                |
| `SequenceTypeInvalid`  | Supported                 | Semantic subclass of `Invalid`.                                |
| `TypeInvalid`          | Supported                 | Semantic subclass of `Invalid`.                                |
| `ValueInvalid`         | Supported                 | Semantic subclass of `Invalid`.                                |
| `ScalarInvalid`        | Supported                 | Semantic subclass of `Invalid`.                                |
| `LiteralInvalid`       | Supported                 | Semantic subclass of `Invalid`.                                |
| `CoerceInvalid`        | Supported                 | Semantic subclass of `Invalid`.                                |
| `AnyInvalid`           | Supported                 | Semantic subclass of `Invalid`.                                |
| `AllInvalid`           | Supported                 | Semantic subclass of `Invalid`.                                |
| `MatchInvalid`         | Supported                 | Semantic subclass of `Invalid`.                                |
| `RangeInvalid`         | Supported                 | Semantic subclass of `Invalid`.                                |
| `LengthInvalid`        | Supported                 | Semantic subclass of `Invalid`.                                |
| `InInvalid`            | Supported                 | Semantic subclass of `Invalid`.                                |
| `NotInInvalid`         | Supported                 | Semantic subclass of `Invalid`.                                |
| `ContainsInvalid`      | Supported                 | Semantic subclass of `Invalid`.                                |
| `ExactSequenceInvalid` | Supported                 | Semantic subclass of `Invalid`.                                |
| `ExclusiveInvalid`     | Supported                 | Semantic subclass of `Invalid`.                                |
| `InclusiveInvalid`     | Supported                 | Semantic subclass of `Invalid`.                                |
| `TrueInvalid`          | Supported                 | Semantic subclass of `Invalid`.                                |
| `FalseInvalid`         | Supported                 | Semantic subclass of `Invalid`.                                |
| `BooleanInvalid`       | Supported                 | Semantic subclass of `Invalid`.                                |
| `UrlInvalid`           | Supported                 | Semantic subclass of `Invalid`.                                |
| `EmailInvalid`         | Supported                 | Semantic subclass of `Invalid`.                                |
| `DirInvalid`           | Supported                 | Semantic subclass of `Invalid`.                                |
| `FileInvalid`          | Supported                 | Semantic subclass of `Invalid`.                                |
| `PathInvalid`          | Supported                 | Semantic subclass of `Invalid`.                                |
| `DatetimeInvalid`      | Supported                 | Semantic subclass of `Invalid`.                                |
| `DateInvalid`          | Supported                 | Semantic subclass of `Invalid`.                                |
| `NotEnoughValid`       | Supported                 | Raised by `SomeOf`.                                            |
| `TooManyValid`         | Supported                 | Raised by `SomeOf`.                                            |

:::note
`MultipleInvalid` carries an extra `error_type` attribute that proxies the first
error's type, where voluptuous has no such attribute. It is additive, so it does
not break voluptuous code: code that never touched `error_type` keeps working,
and code that reads it gets the first error's `error_type`.
:::

## Helpers

| Name                             | Status    | Notes                                                                                    |
| -------------------------------- | --------- | ---------------------------------------------------------------------------------------- |
| `validate`                       | Supported | Decorator that validates a function's arguments and `__return__`.                        |
| `message`                        | Supported | Decorator turning a `ValueError`-raising function into a configurable validator factory. |
| `truth`                          | Supported | Decorator turning a predicate into a validator that returns the value when truthy.       |
| `raises`                         | Supported | Context manager asserting a block raises a given exception.                              |
| `humanize_error`                 | Supported | In `probatio.humanize`. Render an error against the data.                                |
| `validate_with_humanized_errors` | Supported | In `probatio.humanize`. Validate, raising a humanized message.                           |

## Additions beyond voluptuous

These names and options are not in voluptuous; they are Probatio additions, so
they do not affect the drop-in promise (existing code keeps working). Each
carries forward an upstream request.

- `Forbidden`: a marker requiring a key to be absent
  (`{Forbidden("password"): object}`). Carries forward [issue #193](https://github.com/alecthomas/voluptuous/issues/193).
- `TaggedUnion`: a discriminated union that routes on one key's value to the matching
  schema (`TaggedUnion("type", {"grid": ..., "solar": ...})`), reporting the chosen
  branch's own errors and naming the valid tags on a miss. Cases are a `{tag: schema}`
  mapping, or a list of branches that each pin the tag as a literal (read once from
  the branch); the routing table is built once either way. The readable form of a
  `Union` with a hand-written `discriminant`, and the direct equivalent of Home
  Assistant's `cv.key_value_schemas`.
- `Alias`: a key marker accepting a value under one or more alias names and
  emitting it under a canonical name (`{Alias("user_name", "user-name"): str}`).
  Multiple aliases, first-present-wins by declaration order, optional strict
  rename. voluptuous has no equivalent.
- `DataclassSchema`, `create_dataclass_schema`, `is_dataclass`: build a schema
  from a dataclass, validate a mapping, and construct an instance. Carries forward
  draft [PR #533](https://github.com/alecthomas/voluptuous/pull/533).
- `TypedDictSchema`, `create_typeddict_schema`: build a schema from a TypedDict and
  return the validated mapping typed as that TypedDict (nothing constructed, since
  a TypedDict is a plain dict at runtime). voluptuous has no equivalent.
- `Schema[T]`: `Schema` is generic in what a call returns, `Any` by default, so
  `Schema[Config](...)` types the result as a `Config` (a promise nothing checks).
  `DataclassSchema` and `TypedDictSchema` are a `Schema` of their type. A bare
  `Schema` works as before. voluptuous has no equivalent.
- `Exclusive(..., required=True)`: an exclusive group must hold exactly one key
  (an empty group is an error). Carries forward [issue #115](https://github.com/alecthomas/voluptuous/issues/115).
- `Exclusive(..., default=...)`: fill a group member when the exclusive group is
  empty. Carries forward [issue #245](https://github.com/alecthomas/voluptuous/issues/245).
- `IPv4Address`, `IPv6Address`, `IPAddress`, `IPNetwork`, `MacAddress`, `UUID`,
  `Hostname`, `Fqdn`: network and identifier validators; they validate and
  return the value unchanged (wrap with `Coerce` for the parsed object).
  `NormalizeMacAddress` returns a MAC in canonical form, and `Port` returns an `int`.
  Common across ecosystems, reinvented across Home Assistant and ESPHome.
- `Time`, `Duration`, `TimeZoneInfo`, `TimeZone`: time-of-day (the sibling of
  `Date`/`Datetime`), duration validation, IANA zone validation, and UTC offset
  validation, each returning the value unchanged. `Time`
  is voluptuous [issue #335](https://github.com/alecthomas/voluptuous/issues/335); the others recur across ecosystems.
- `AsDatetime`, `AsDate`, `AsTime`, `AsTimedelta`, `AsTimezone`: the object-returning
  siblings of `Datetime`/`Date`/`Time`/`Duration`/`TimeZone`, parsing to a
  `datetime`/`date`/`time`/`timedelta`/`datetime.timezone` instead of validating and
  passing the value through. The date and time ones parse ISO 8601 by default (standard
  library only, for deterministic results), or a `strptime` format; `AsDatetime` can
  require a timezone-aware result. (`TimeZoneInfo` has no `As*` sibling:
  `Coerce(zoneinfo.ZoneInfo)` gives the object, since the constructor takes the name.)
- `FromEpoch`: parse a Unix timestamp (seconds or milliseconds) into a
  timezone-aware UTC `datetime`. Common in APIs and device payloads.
- `EnsureList`, `Slug`, `Positive`, `Negative`, `NonNegative`, `MultipleOf`,
  `Percentage`, `FromPercentage`: list-wrapping, slug format, sign conveniences,
  integer-multiple, and a 0 to 100 percentage (`Percentage` validates and returns the
  value; `FromPercentage` parses it to a `float`). Common config helpers.
- `Secret`: a key marker that redacts the key's value from validation error
  output (`<redacted>` instead of the value), so a rejected credential does not
  leak into rendered validation error output. Composes with the presence markers
  by nesting (`Optional(Secret("password"))`). Voluptuous has no equivalent.
- `NonEmpty`, `Byte`, `SmallFloat`, `IsRegex`: a non-empty check, 0 to 255 and 0
  to 1 bounded numbers, and a "value is a compilable regex" check.
- `Multiply`, `Divide`, `Offset`, `Round`, `RoundUp`, `RoundDown`, `Snap`, `Abs`,
  `Modulo`, `Remap`, `Scale`: arithmetic mutators for the small calculations common on
  device and sensor fields (a gain, a unit divide, a shift, rounding up/down or to a
  nearest step, a magnitude, a modulo wrap-around, a range remap like the Arduino
  `map()`, or the whole affine transform in one `Scale`). Readable, composable
  stand-ins for `Coerce(lambda ...)`.
- `CollapseWhitespace`, `RemovePrefix`, `RemoveSuffix`, `Truncate`: string
  normalizers beyond the plain transforms (squeeze internal whitespace, strip a known
  prefix or suffix, cap the length). Unlike `Lower`/`Strip`, they reject a non-string
  rather than coercing it.
- `Map`, `EmptyToNone`: `Map` translates a value through a table you supply (a device
  status code to a name), the bring-your-own-mapping answer to a domain conversion so
  probatio never picks a disputed table; `EmptyToNone` turns an empty string or
  container into `None` (the "empty means unset" shape), the near-reverse of
  `DefaultTo`.
- `Split`, `Join`, `Sort`, `Dedupe`, `First`, `Last`, `Without`: collection shapers.
  `Split`/`Join` convert between a delimited string and a list; `Sort` and `Dedupe`
  are the doing siblings of the `Sorted` and `Unique` validators; `First`/`Last` pick
  an element; `Without` prunes listed values (so `Without(None)` clears the holes).
- `JSONString`, `FromJSONString`: validate a JSON string (and optionally the decoded
  value against an inner schema); `JSONString` returns the string unchanged, while
  `FromJSONString` returns the decoded value.
- `IsSymlink`, `IsSocket`, `IsFifo`, `IsBlockDevice`: filesystem predicates for the
  special file types, alongside `IsDir`/`IsFile`.
- `Alpha`, `Alphanumeric`, `ASCII`, `PrintableASCII`, `NoWhitespace`,
  `StartsWith`, `EndsWith`, `ByteLength`, `HexColor`: character-class and affix
  string checks, UTF-8 byte length, and a hex color.
- `Base64`, `Hex`, `Sorted`, `ULID`, `Latitude`, `Longitude`: base64/hex
  validation, an ascending-order check, a ULID, and geographic coordinate bounds.
- `CreditCard`, `IBAN`, `DataURI`, `E164`: format and checksum validators (Luhn,
  ISO 13616 mod-97, RFC 2397 data URIs, international phone format). Pure checks, no
  network or extra dependency. voluptuous has none of these.
- `RequiredWith`, `RequiredWithout`, `RequiredIf`, `Check`: cross-field rules over a
  whole mapping (used after a dict schema with `All`), for conditional requirements
  (on a key's presence, absence, or value, combined with an any/all mode) and an
  arbitrary predicate. voluptuous has no equivalent.
- `AtLeastOne`, `AtMostOne`, `ExactlyOne`, `AllOrNone`: key-group presence rules
  over a mapping, for how many of a set of keys may or must appear. The dict-level
  form of `Inclusive`/`Exclusive`. They reject a non-mapping by default
  (`require_mapping=False` to opt out). Home Assistant and ESPHome roll their own
  `has_at_least_one_key`/`has_none_or_all_keys`; voluptuous has no equivalent.
- `Immutable`, `WriteOnce`: transition rules that compare new data against its
  previous value (passed as the call's `context`), rejecting a change to an
  immutable field or a second write to a write-once one. voluptuous has no
  equivalent.
- A callable `extra=`: decides per unknown key, returning `ALLOW_EXTRA`,
  `REMOVE_EXTRA` or `PREVENT_EXTRA` for that key (or raising `Invalid`), so one
  schema can drop a known stray key and still reject the rest. voluptuous takes
  only the constants and raises `TypeError` for a callable at construction, so no
  working voluptuous code is affected. A class is still read through `int()`, as
  voluptuous reads it.
- `ExtraKeysInvalid` with `.candidates`: an unknown key under `PREVENT_EXTRA`
  reports the closest known keys ("did you mean ...?") and carries them on the
  error, instead of a bare "extra keys not allowed". ESPHome forks voluptuous
  internals for this; first-class here, so any consumer gets the suggestion.
- `__probatio_validate__`: a protocol a type defines (a classmethod) to validate a
  raw value of itself, used in place of the bare `isinstance` check when that type
  is a schema. `EnumInvalid` is the error its built-in consumer (an enum class)
  raises. voluptuous has no such hook.
- `__probatio_encode_as__`: an attribute a callable sets to a Probatio schema, which
  `to_json_schema`, `to_openapi` and `to_field_list` render in its place, so a
  function the encoders cannot see into still documents what it validates to.
  Validation never reads it. voluptuous has no such hook.
- `current_context` with `schema(data, context=...)`: an optional call argument
  that hands per-call state to validators that read `current_context()`, so one
  compiled schema validates against state known only at call time. Additive (a
  plain `schema(data)` is unchanged). voluptuous has no equivalent.

## Intentional deviations

Compatibility is the target, and what is not listed here is meant to behave the
same: a difference you find that is not on this list is a bug, so please report it.
Most entries are deliberate improvements over a sharp edge. A few are voluptuous
internals Probatio does not reproduce, or corners where neither behavior is
useful; those say so. voluptuous's own 0.16.0 test suite runs against Probatio in
CI: 115 tests pass, and the other 52 are known divergences, marked as strict
expected failures. A failure in one of the 115 fails the run, and so does a marked
test that starts to pass. A new difference inside a test that is already marked
would not show there; Probatio's own differential tests are for that.

Each entry reads the same way: the behavior, then what voluptuous does, then what
Probatio does.

- **An `int` in a `float` schema (`Schema(float)(5)`, ADR-017).** voluptuous
  validates `float` by `isinstance`, so an `int` is rejected. Probatio honors the
  PEP 484 numeric tower: an `int` is a valid `float` value, so it is accepted and
  normalized to `float` (`5` becomes `5.0`), while `bool`, a string, and `None` are
  still rejected. This aligns the validator with the `{"type": "number"}` that
  `to_json_schema` already emits. On its own, `float` only widens: a value
  voluptuous rejected is now accepted. Beside something that would have taken the
  `int`, it changes results voluptuous already had: `Any(float, int)(5)` returns
  `5.0` where voluptuous returns `5` through the `int` branch (the same for `Union`
  and for a list `[float, int]`). A `float` matcher now matches an `int` too, so
  `Remove(float)` in a list drops ints, and a `{float: ...}` type key takes an int
  key before an `int` key can: `{float: int, int: str}` rejects `{5: "x"}`, which
  voluptuous accepts. Put `int` first (`Any(int, float)`) to keep an `int` an
  `int`.
- **A parameterized container as a schema (`list[int]`, `dict[str, str]`).**
  voluptuous calls the alias like any callable, so `list[int]` runs `list(value)`:
  it checks no item, accepts any iterable, and turns `"abc"` into
  `["a", "b", "c"]`. Probatio validates the type arguments, the way
  `DataclassSchema` reads the same annotation on a field: `list[int]` is `[int]`,
  `dict[str, str]` is `{str: str}`, and `set`, `frozenset` and `tuple` follow
  suit, the `typing.List` spellings included. A string or a tuple for a
  `list[...]`, or a list of pairs for a `dict[...]`, is rejected instead of
  converted. A type argument that cannot be validated, like
  `list[Iterable[int]]`, raises `SchemaError` when the schema is built.
  `to_json_schema` and `to_openapi` render the schema it validates as, so
  `tuple[int, str]` documents both positions.
- **`Extra` beside another key that matches by shape (`{Extra: int, str: str}`).**
  voluptuous tries the keys that match rather than name a key in a fixed order:
  `Remove` keys, other markers, callables, then types. Its source says `Extra`
  comes last, but `Extra` is a function there, so it is ranked with the callables:
  it is tried before every type key, and before a callable key written after it.
  Probatio follows the same order and does put `Extra` last, wherever it is
  written and also inside a marker like `Optional(Extra)`, so it only catches the
  keys nothing else matched. A `Remove(Extra)` is tried first, like any `Remove`.
- **A `Remove` beside another key that accepts the same value
  (`{Remove(str): int, str: int}`).** In voluptuous a `Remove` that matches only
  marks the key: the keys tried after it still get a turn, the entry is kept when
  one of them accepts it, and it is dropped only when none does. So
  `{Remove("old"): int, Extra: object}` never removes anything. In Probatio a
  `Remove` that matches, removes: `{"k": 1}` comes back as `{}`. Among the keys
  that match by shape a `Remove` is tried first, so this does not depend on where
  it is written. A key the schema names literally is still found before any of
  them, in both libraries: `{Remove(str): int, "k": int}` keeps `k`. What both
  libraries also share is the other half: a `Remove` whose value does not match
  passes the key on to the keys after it.
- **A validator as the key of an `Inclusive`/`Exclusive` group.** A group member
  is usually a literal key (`Inclusive("host", "server")`), but the marker accepts
  any key schema, including an `Any` of names
  (`Inclusive(Any("hours", "minutes"), "duration")`). voluptuous never counts such
  a member as present, which leaves `Inclusive` unsatisfiable (no input containing
  another member of the group is ever accepted, whatever the `Any` names hold) and
  `Exclusive` a silent no-op (the member never triggers the exclusion). Probatio
  treats the key as one member satisfied by any of the names it lists, so
  `Inclusive(Any("hours", "minutes"), "d")` with `Inclusive("name", "d")` accepts
  `{"hours": 1, "name": "tea"}` and rejects either one alone. A strict improvement:
  the voluptuous readings make the group either impossible or meaningless.
- **The value `humanize_error` shows for a group error.** An `Exclusive` or
  `Inclusive` error sits at the group's name (`<g>`), which is not a key in the
  data. voluptuous looks it up as one anyway: usually that finds nothing and
  shows `Got None`, but a real key that shares the group's name has its value
  shown instead, though it has nothing to do with the error. Probatio does not
  look the group up, so a group error always shows `Got None`.
- **The rendered error string, `str(error)` (ADR-015).** voluptuous renders
  `expected int for dictionary value @ data['server']['port']`. Probatio renders
  the same error as `expected int at 'server.port'`: the path is a dotted trail
  (sequence indices as `[n]`, so `at 'hosts[2].name'`), and the error-type clause
  is not rendered. A non-mapping is rejected as "expected a mapping" instead of
  "expected a dictionary" (the engine accepts any `Mapping`, and the message now
  says so). The attributes are unchanged: `path`, `msg`, `error_message`, and
  `error_type` keep their voluptuous semantics, so code that reads them (rather
  than parsing the rendered string) is unaffected. Code that string-matches
  `str(error)` should switch to `path` and `error_message`, or to `as_dict()`.
- **Reworded default messages (ADR-015).** A handful of voluptuous default
  messages were broken or developer-speak; Probatio words them for the person
  reading them. `Literal` reads `expected {lit}` instead of
  `{value} not match for {lit}`. `Unordered` reads "expected a sequence",
  "expected a sequence of N items", and "item N (...) does not match any
  validator" instead of "Value ... is not sequence!", "List lengths differ,
  value:N != target:M", and "Element #N (...) is not valid against any
  validator". The filesystem predicates lose their stray capitals ("not a
  directory", not "Not a directory"). `Boolean` reads "expected a boolean".
  `FqdnUrl` reads "expected a URL" for a value that is no URL at all and "expected
  a URL with a fully-qualified domain name" for one whose host is not fully
  qualified, instead of "expected a fully qualified domain name URL" for both.
  `Number` messages start lower-case and read "value must be a number enclosed in
  a string" (voluptuous: "Value must be a number enclosed with string"). `Contains`
  names what was missing ("value must contain 3") instead of "value is not
  allowed". `In` and `NotIn` over a container that cannot be sorted list it in
  iteration order (no fixed order for a `set`): `In({"a": 1, 2: "b"})` reads "value must be one of ['a', 2]",
  where voluptuous puts `2` first. Classes, paths, and translation keys are
  unaffected; only the sentence changed. One exception class differs: `SomeOf`
  with neither `min_valid` nor `max_valid` raises `ValueError` where voluptuous
  raises `AssertionError`.
- **Recursive `Self` on cyclic or very deep data.** voluptuous crashes with
  `RecursionError`. Probatio raises a clean `Invalid` with a path, caught with the
  rest of your errors. The depth limit tracks a fraction of the interpreter's
  recursion limit, so raising `sys.setrecursionlimit` allows deeper data, up to the
  point where the operating system's own stack is the real ceiling; past that a
  very high limit can still overflow, so keep the limit within reason.
- **`from_json_schema` on untrusted input.** voluptuous can hang or overflow the
  stack. Probatio refuses a catastrophically backtracking `pattern` and a
  pathologically deep document with `SchemaError`.
- **`MultipleInvalid.error_type`.** voluptuous has no such attribute. Probatio
  proxies the first error's type. Additive, so existing code is unaffected.
- **`args` of a validation error (`err.errors[0].args`).** voluptuous builds each
  error with its message, so `args[0]` is the message. Probatio renders a built-in
  message on first use: an error raised without an explicit message (`Range(min=5)`
  against `1`, a failed type check) holds `(None,)` in `args` until `.msg`,
  `error_message`, or `str(err)` is read, and the message after that. An error with
  an explicit message has it in `args` from the start: one you construct yourself
  (`Invalid("boom")`), and one from a validator given `msg=`. `MultipleInvalid.args`
  holds the list of errors in both. Read `.msg` or `error_message`, not `args`.
- **Comparing a `Remove` marker (`Remove("b") == "b"`).** voluptuous compares a
  `Remove` to the key underneath it, so that is `True`, while hashing it by
  identity, so equal markers hash differently and the hash/equality contract is
  broken. Probatio both compares and hashes `Remove` by identity, so it is `False`.
  This covers every direct `==` against a `Remove`, whatever is on the other side:
  a bare key, or another marker for the same key (`Remove("b") == Required("b")`).
  Schema behavior is unaffected: a `Remove` still replaces the key it shadows when
  merged with `extend`, and several `Remove` markers still coexist in one schema.
  Every other marker compares to its underlying key the way voluptuous does.
- **Missing complex required key (`Required(Any("a", "b"))`).** voluptuous reports
  it twice (the "at least one of [...]" error plus a redundant "required key not
  provided"). Probatio reports the single meaningful error; the first error matches
  voluptuous.
- **A presence marker wrapping another (`Required(Exclusive("a", "g"))`,
  `Optional(Required("a"))`).** voluptuous builds the schema and honors only the
  outer marker; the inner one is silently ignored. So
  `Required(Exclusive("a", "g"))` beside `Exclusive("b", "g")` accepts
  `{"a": 1, "b": 2}`, and
  `Optional(Required("a"))` accepts `{}`. Probatio raises `SchemaError` when the
  schema is built ("a mapping key carries two presence markers"), so the conflict
  surfaces instead of half applying. `Secret` is not a presence marker and still
  nests (`Optional(Secret("password"))`).
- **A required key that matches by shape, with a default
  (`{Required(str, default=1): int}`).** voluptuous rejects every input with this
  schema, `{}` and `{"k": 2}` alike, with `expected str` at the path `[str]`.
  Probatio fills the default under the key `str` itself, so `{}` returns
  `{str: 1}`, and `{"k": 2}` passes unchanged. With `Optional` instead, Probatio
  fills nothing (`{}` stays `{}`) and voluptuous rejects the same way. Neither
  reading is useful: give a default only to a literal key.
- **Non-dict `Mapping` input (a `MappingProxyType`, a multidict, a custom
  mapping).** voluptuous rejects it with "expected a dictionary". Probatio
  validates any object implementing the `Mapping` protocol and returns a plain
  `dict`. A genuine `dict` subclass, on the other hand, is preserved as its own
  class, the same as voluptuous, so a `NodeDictClass` comes back as a
  `NodeDictClass`. A mapping schema builds a new instance, so attributes the
  input carried (the `__config_file__` and `__line__` slots of a
  `NodeDictClass`) are not copied over, in either library. A strict superset, so
  existing dict code is unaffected.
- **An `Object` schema on a class with a single string slot
  (`__slots__ = "name"`).** voluptuous reads the string as one slot per character
  and fails with an `AttributeError`. Probatio reads it as the one slot it names,
  the way Python does.
- **A callable validator raising `ValueError("reason")`.** voluptuous reports a
  bare "not a valid value", dropping the reason. Probatio appends it: "not a valid
  value: reason". A `ValueError` with no message stays bare.
- **An enum member as a schema or mapping key (`{Color.RED: str}`).** voluptuous
  rejects it with `SchemaError` (added upstream in [PR #537](https://github.com/alecthomas/voluptuous/pull/537), not yet released).
  Probatio accepts it: a member is matched by equality as a scalar, and works as a
  literal key, with `Required`/`Optional`, and as a value.
- **An enum class as a schema (`Schema(Color)`).** voluptuous treats it as a type
  and validates by `isinstance`, so it accepts only an already-built member and
  rejects the member's value. Probatio accepts a member unchanged or any value that
  maps to one, returning the member, so the string a loader hands you (`"red"`)
  validates and you get `Color.RED` back. A strict widening: input that was valid
  before still is, and the rejection now carries the list of valid values.
  Acceptance is whatever the enum's own constructor allows, so an `IntEnum` takes a
  numeric equivalent (`1.0`, `True`) and an `IntFlag` builds a combined value from
  any integer (`Schema(Perm)(3)` is `Perm.R | Perm.W`), the same as `Coerce` of
  that enum. Use an explicit `In([...])` when you need to accept only the exact
  listed members.
- **`StrEnum` members in an `In` or `NotIn` message (`In([Field.A, Field.B])`).**
  voluptuous formats the members with their repr:
  `value must be one of [<Field.A: 'a'>, <Field.B: 'b'>]`. Probatio shows a `str`
  subclass by its value, so the message reads `value must be one of ['a', 'b']`,
  the same as with plain string members. The structured placeholders hold the same
  plain `str` values, so a translation renders them the same way. Only the sentence
  changes: validation results, error classes, and paths are unaffected.
- **A `(str, Enum)` member as an `Inclusive` or `Exclusive` group name
  (`Exclusive("to", Field.TO)`).** voluptuous formats the group with `str()`, which
  for a `(str, Enum)` mixin is the member name, in the message and in the path
  segment: `two or more values in the same group of exclusion 'Field.TO'` at
  `<Field.TO>`. Probatio shows a `str` subclass by its value in both places, so the
  message reads `... group of exclusion 'to'` and the path segment is `<to>`, the
  same as with a plain string group. The `group` placeholder holds that plain
  `str`, and the path segment compares equal to the group's value (`"to"`). The
  same segment is used for the `Exclusive(..., required=True)` error of an empty
  group. A `StrEnum` group reads `'to'` and `<to>` in both libraries. Which keys
  share a group and the error classes are unaffected.
- **`Coerce(T)` on a value already of type `T` whose constructor rejects it
  (`Coerce(uuid.UUID)(a_uuid)`).** `uuid.UUID(a_uuid)` raises, so voluptuous reports a
  `CoerceInvalid`. Probatio returns the value unchanged, making `Coerce` idempotent, so
  re-validating an already-coerced value does not fail. This only affects a value that
  voluptuous would have rejected (a value that converts, or is not already a `T`, is
  unchanged), so it is a strict widening.
- **A built-in validator on a wrong-typed value (`Replace("a", "b")(42)`,
  `Number()(None)`).** voluptuous leaks a raw `TypeError`/`ValueError` from the
  underlying call (fixed upstream in [PR #540](https://github.com/alecthomas/voluptuous/pull/540) and [PR #539](https://github.com/alecthomas/voluptuous/pull/539), not yet released).
  Probatio raises a clean `Invalid` (a `MatchInvalid` for `Replace`, an `Invalid`
  for `Number`).
- **A signaling `Decimal` (`Decimal("sNaN")`) compared by a numeric validator
  (`Range`, `In`, `Equal`, `MultipleOf`).** A signaling NaN raises
  `decimal.InvalidOperation` on any comparison, which voluptuous leaks. Probatio
  catches the `ArithmeticError` and reports a clean `Invalid` (the value fails the
  check), so a crafted value cannot leak a raw exception.
- **A quoted email local part (`"a..b"@example.com`).** voluptuous's email regex
  accepts the RFC quoted-string form of the local part; Probatio's `Email` does
  not (it validates the common unquoted form with plain string checks, no
  backtracking regex). The quoted form is effectively never used in configuration.
- **`extend` with another `Schema` (`base.extend(other_schema)`).** voluptuous
  raises `AssertionError` (added upstream in [PR #538](https://github.com/alecthomas/voluptuous/pull/538), not yet released). Probatio
  merges the extension's keys with its `required` intent preserved (recursively);
  its `extra` must match the result's, so pass its `.schema` dict for a raw merge.
- **A list with several failing items (`[{"name": str}]` against two bad items).**
  voluptuous stops at the first failing nested item, reporting one error (open
  request, [issue #171](https://github.com/alecthomas/voluptuous/issues/171)). Probatio reports every failing item, each with its index in
  the path. Existing error-iterating code is unaffected.
- **A list with several element schemas (`[{"a": int}, {"a": str}]`).** voluptuous
  tries the candidates in order and stops at the first one that fails below the
  item (inside a nested mapping or list), so `[{"a": "s"}]` is rejected with
  `expected int` at `[0, 'a']` and `{"a": str}` is never tried. Probatio tries every
  candidate and accepts it. A candidate that fails at the item itself (`[int, str]`
  against `["s"]`) moves on to the next one in both. A strict widening, and what
  [issue #142](https://github.com/alecthomas/voluptuous/issues/142) asks for.
- **A failing `Any` (or `Union`) whose branches are lists
  (`Any([int], [{"a": int}])` against `[1, {"a": "x"}]`).** Both reject, but they
  can report a different branch. `Any` reports the branch whose first error is
  deepest. A voluptuous list stops at the first item that fails below the item and
  keeps only that error, so the second branch's first error is at `[1, 'a']` and
  wins. A Probatio list reports every failing item in order, so that branch's first
  error is "expected a mapping" at `[0]`, no deeper than the first branch's `[1]`,
  and Probatio reports the first branch: `expected int` at `[1]`. Here only the
  reported error differs. A list branch with several element schemas can also
  accept more, which is the entry above.
- **`FqdnUrl` and a dot outside the host, and URLs as bytes.** voluptuous looks for
  a dot anywhere before the path, so `FqdnUrl` accepts `http://user.name@localhost`
  there: the dot is in the user name, and the host is not fully qualified. Probatio
  looks at the host and rejects it. Bytes differ too: `FqdnUrl` accepts
  `b"http://example.com"` in Probatio and rejects it in voluptuous, and `Url`
  rejects `bytearray(b"http://example.com")` in Probatio and accepts it in
  voluptuous. `Url` accepts `bytes` in both.
- **The error for a set item, and for an empty list or set schema.** For a set
  item that fails (`{int}` against `{"x"}`), voluptuous reports "invalid value in
  set" (or "in frozenset") at the set itself, once per failing item, without
  saying which item or why. Probatio reports the item's own error ("expected int")
  with its position in the path. A set has no order, so that position is where
  the item came up while iterating: use it to tell the errors apart, not to index
  the set. For an empty schema that is given items (`[]` against `["x"]`),
  voluptuous reports one "not a valid value" whose path holds the list's own
  items, and "invalid value in set" for a set. Probatio reports "invalid value"
  per item, at the item's position. What is accepted is the same.
- **A set schema with a transforming element (`{Coerce(int)}`).** voluptuous
  returns the set with its elements untransformed (bug, [issue #400](https://github.com/alecthomas/voluptuous/issues/400)). Probatio
  applies the element schema to set items like it does to a list, so a `Coerce`
  actually coerces.
- **A failing `Any` whose branches are all concrete (`Any(int, str, None)`).**
  voluptuous reports only the first branch ("expected int") or "not a valid value"
  (open request, [issue #412](https://github.com/alecthomas/voluptuous/issues/412)). Probatio lists every expected branch ("expected int
  or str or None") as `AnyInvalid`. A branch that is an arbitrary validator has no
  label, so `Any` still surfaces that branch's error.
- **`Maybe` is not an `Any` (`isinstance(Maybe(int), Any)`).** voluptuous
  implements `Maybe(x)` as a function that returns `Any(None, x)`, so the result
  is an `Any`: `isinstance` says `True`, it has `.validators`, and it reprs as
  `Any(None, <class 'int'>, msg=None)`. Probatio's `Maybe` is a validator class of
  its own: `isinstance(Maybe(int), Any)` is `False`, there is no `.validators`,
  and it reprs as `Maybe(<class 'int'>, msg=None)`. What it accepts is the same,
  with one corner: Probatio lets through only `None` itself (`value is None`),
  where voluptuous also lets through an object that compares equal to `None`. A
  rejected value raises `MultipleInvalid` whose error is the wrapped schema's
  (`expected int`, a `TypeInvalid`), where voluptuous reports "not a valid
  value". Code that
  inspects a schema tree for `Any` nodes sees a `Maybe` instead.
- **An unknown key under `PREVENT_EXTRA` (`{"name": str}` given `{"nmae": ...}`).**
  voluptuous raises a bare `Invalid("extra keys not allowed")`. Probatio raises
  `ExtraKeysInvalid("not a valid option, did you mean 'name'?")`, carrying the
  close matches on `.candidates`. The stable `code` stays `extra_keys_not_allowed`,
  so code matching on it is unaffected; only the rendered string changed.
- **Keyword parameter names.** Probatio renames a few of voluptuous's parameters
  for clarity: `Marker`/`Remove` take `schema` (voluptuous `schema_`); `Msg` takes
  `validator` (voluptuous `schema`); `DefaultTo` takes `default` (voluptuous
  `default_value`). Positional calls are unaffected; only keyword callers using
  the old names need to update. The attributes keep voluptuous's names too:
  `Msg(...).schema` and `DefaultTo(...).default_value` read and assign as they do
  there.
- **A `clsoverride` that is not an `Invalid` subclass.** `IsTrue`, `IsFalse`,
  `Boolean`, `Email`, `Url`, `FqdnUrl`, `IsFile`, `IsDir`, `PathExists`, and the
  functions you decorate with `message` take a `clsoverride` keyword that sets the
  error class they raise, in both libraries. voluptuous raises whatever class it
  is given, so a `ValueError` comes out of the schema as a generic "not a valid
  value" and any other exception escapes it. Probatio raises `SchemaError` when
  the validator is built from a class that is not an `Invalid` subclass.
- **`Inclusive` positional argument order.** Probatio is
  `Inclusive(key, group, msg=None, default=UNDEFINED, description=None)`, matching
  the other markers; voluptuous puts `description` before `default`. Pass `default`
  and `description` by keyword to be safe across both.
- **`discriminant` on `All`/`Any`.** A tagged-union discriminant is honored on
  `Union` (alias `Switch`), not on `All`/`Any`; passing it to `All`/`Any` has no
  effect. Use `Union` for a discriminated union.
- **An `ExactSequence` element error carries the element's index in the path**
  (`at '[1]'`), where voluptuous reports the bare parent path. Probatio's path is
  more precise; existing path-walking code sees a deeper path.
- **The order of multiple missing-required-key errors** is the schema's definition
  order in Probatio, and hash (set) order in voluptuous. The first error still
  matches whenever any non-missing error is present; only the ordering among
  several all-missing keys differs.
- **Reassigning `schema.extra` after construction.** voluptuous reads it when it
  validates, so `s = Schema({"a": int})` followed by `s.extra = ALLOW_EXTRA` then
  accepts an extra key, and the reverse change rejects one. Probatio compiles the
  policy into the schema once, when the schema is built, so reassigning `extra`
  after that does not change validation. With the default eager build that is at
  construction. With `BuildPolicy.LAZY` the build can wait, at the latest until
  the first validation, and a change made before it still takes effect. When
  exactly a lazy schema builds is not something to plan around (an explicit
  `compile=` and a call to `.compile()` both build sooner, and a subclass builds
  from the settings it was constructed with), so build a new
  schema instead, carrying over what the old one had
  (`Schema(s.schema, required=s.required, extra=ALLOW_EXTRA)`). Reassigning `required`
  has no effect in voluptuous, and in Probatio only in that same window before a
  deferred build.
- **Giving a marker a default after the schema is built.** Both libraries read a
  marker's `default` when they validate, so a default reassigned later, or one a
  marker subclass computes in a `default` property, applies to the next
  validation. One case differs: an optional marker built without a default.
  With `m = Optional("b")` and `s = Schema({m: int})`, setting
  `m.default = lambda: 5` makes voluptuous fill in `{"b": 5}`, while Probatio
  still returns `{}`. Probatio reads the default of a `Required` key, of a marker
  that had a default when the schema was built, and of a marker whose class
  defines `default` as a property or other data descriptor; reading every optional
  key's marker on every validation would cost the common case. This applies to
  `Optional`, `Inclusive`, `Exclusive`, and `Alias`. Give the marker its default
  before you build the schema, or compute it in a property.
- **Changing a validator's settings after the schema is built.** voluptuous
  reads a validator's settings each time it runs, so reassigning `Coerce.type`,
  a `Range` or `Length` bound, `Match.pattern`, or `In.container` changes the
  next validation. Probatio's regular engine does the same. A compiled schema
  does not: its generated code bakes in the settings of `Coerce`, `Range`,
  `Length`, `Match`, and `In` as they were when the code was generated, and keeps
  using them for values it accepts. Under the default `AUTO` policy a schema
  compiles on its own after enough calls, so this applies without asking for
  compilation. Changing the contents of an `In`
  container in place is still seen, since the compiled code holds the container
  itself. Reading every setting live would cost every compiled call, for a
  change real schemas do not make: build a new validator and a new schema
  instead.
- **How often a marker's `default` is read.** voluptuous reads it twice for a
  missing key, and once more for every key that is present. Probatio reads it
  once, and only when the key is missing. So a `default` property that raises
  raises only when its key is missing, where voluptuous raises on every
  validation, the key present or not. One exception to "once": when a compiled
  schema hits something its generated code leaves to the regular engine (any
  failure, for one), validation starts over there, and a default that was already
  read is read again. Keep a `default` property free of side effects.
- **Overriding voluptuous's compile internals (`_compile` and the
  `_compile_*` family, such as `_compile_mapping` or `_compile_dict`, on a
  `Schema` subclass, `__voluptuous_compile__` on a validator).** voluptuous calls
  them while building the schema, so an override changes how it validates.
  Probatio has its own compiler and calls none of them: the subclass validates as
  a plain `Schema`, and a validator with `__voluptuous_compile__` is used as a
  plain callable (its `__call__` runs). An object that has the hook and no
  `__call__` is not a validator to Probatio at all: it is a literal, matched by
  equality. A class that has the hook is a type check like any other class
  (`isinstance`). Probatio does not stay silent about it: defining such a
  subclass, or building a schema that uses a class with `__voluptuous_compile__`,
  emits a `UserWarning`, once per class, that names the class and the method.
  Every such message starts with "Probatio never calls the voluptuous compile
  hook", for a `filterwarnings` pattern. The warning covers a schema node: a
  validator, a class, a literal, or a mapping or sequence. A marker subclass with
  the hook (a `Required` or `Remove` of your own) is not checked, and neither is
  a hook attached to a class after it was defined. These are private hooks, not
  public API.
  For custom validation write a callable validator, or define
  `__probatio_validate__` on a type.

These match what the [Compatibility](/getting-started/compatibility/) and
[Migrating from voluptuous](/getting-started/migrating-from-voluptuous/) pages
describe. If you hit a difference that is not here, treat it as a bug.

## What Probatio does not mirror

Voluptuous has no `__all__`, so `dir(voluptuous)` returns everything the module
happens to import: standard-library modules, regex constants, and internal
helpers, none of which are part of its intended public API. Probatio defines an
explicit `__all__` and does not re-export these. Reaching for one of them was
already reaching into voluptuous internals.

The notable names, so you are not surprised:

- `Enum`: the standard-library `enum.Enum`, leaked into the namespace. Reach for
  `import enum`.
- `Decimal`, `InvalidOperation`: the standard-library `decimal` types. Reach for
  `from decimal import Decimal`.
- `Generator`: `collections.abc.Generator`. Reach for
  `from collections.abc import Generator`.
- `collections`, `datetime`, `inspect`, `itertools`, `os`, `re`, `sys`, `typing`,
  `urlparse`: imported standard-library modules. Import them yourself.
- `DOMAIN_REGEX`, `USER_REGEX`, `primitive_types`: internal regex and type
  constants. Not public; do not depend on them.
- `DefaultFactory`, `VirtualPathComponent`: internal type aliases and helpers. Not
  public.
- `extra`, `cache`, `wraps`, `contextmanager`, `basestring`: internal helpers and
  imported builtins. Not public.
- `er`: an alias of `voluptuous.error`. Use the `error` submodule directly.

None of these are validators or markers. If your code uses one, it is coupled to
a voluptuous implementation detail, and you want to import the real thing
directly.

## Submodule imports

The submodules resolve too, so code that imports voluptuous internals has a
Probatio counterpart.

| voluptuous module           | Probatio module       |
| --------------------------- | --------------------- |
| `voluptuous`                | `probatio`            |
| `voluptuous.error`          | `probatio.error`      |
| `voluptuous.validators`     | `probatio.validators` |
| `voluptuous.humanize`       | `probatio.humanize`   |
| `voluptuous.schema_builder` | `probatio.schema`     |

For dependencies that import voluptuous internals under the `voluptuous` name
(not Probatio), `probatio.compat.install_as_voluptuous()` aliases Probatio into
`sys.modules` so every later `import voluptuous` resolves to probatio. The
[Compatibility](/getting-started/compatibility/) page covers what it registers
and how and when to call it.
