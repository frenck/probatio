---
title: Security
description: Probatio's safety model for validating untrusted data and schemas.
---

Probatio sits at the edge of a program: it validates data that came from
somewhere you do not control. That data is often hostile, and through
`from_json_schema` even the _schema_ can be hostile. This page is honest about
what Probatio defends against, how, and where the responsibility stays with you.

## Threat model

The thing Probatio touches most is untrusted data. A developer writes a schema,
Probatio validates incoming values against it. That direction is safe: a schema
is plain Python the developer wrote, and validating data against it does not
expose any code-execution surface. Probatio does not `eval`, `exec`, `pickle`,
or `marshal` the values it validates. There is no path where validating data
runs attacker code.

The harder case is `from_json_schema` (and `from_openapi`). There the schema
itself is decoded from an untrusted document. That widens the attack surface,
because now both the data and the rules describing it are attacker-controlled.

An attacker against this surface is not after code execution; there is none to
get. The realistic goals are denial of service: burn CPU until the process is
useless, or exhaust the stack and crash the interpreter. Probatio's safeguards
target exactly those two outcomes.

:::note
"Untrusted schema" means a JSON Schema or OpenAPI document you decode with
`from_json_schema` or `from_openapi`. A schema you write in Python is trusted
code, the same as the rest of your program.
:::

## Threats and mitigations

| Threat                                    | Vector                                                       | Mitigation                                                                                                                       |
| ----------------------------------------- | ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| Catastrophic backtracking (ReDoS)         | A `pattern` in an untrusted JSON Schema, compiled to a regex | `from_json_schema` refuses a nested unbounded quantifier with `SchemaError`, before it compiles                                  |
| Stack exhaustion from a deep document     | A pathologically nested untrusted JSON Schema                | The decoder caps nesting depth and raises `SchemaError` instead of overflowing the stack                                         |
| Stack exhaustion from deep or cyclic data | Crafted data run through a recursive `Self` schema           | A recursion depth guard raises a clean `Invalid` instead of `RecursionError`                                                     |
| Arbitrary object construction from YAML   | Tags in an untrusted YAML payload                            | Probatio never parses YAML (or anything else), so it adds no deserialization surface; parse with a safe loader before validating |

These guards cover the specific shapes in the table, and only those. What they
do not do is bound the overall size of the input: a validator cannot know how
much data is too much for your application, so capping the size and shape of
what you hand to a schema stays the calling application's job. The project's
[security policy](https://github.com/frenck/probatio/blob/main/.github/SECURITY.md)
draws the same line in its out-of-scope list.

## Regex denial of service

Python's `re` engine backtracks, so a pattern like `(a+)+$` runs in exponential
time on crafted input. There is no safe timeout for `re` in pure Python, so the
only defense is to refuse the dangerous pattern before compiling it.

`from_json_schema` does that. When a `pattern` contains a nested unbounded
quantifier (an unbounded repeat applied to a group that is itself unbounded),
the decoder raises `SchemaError` rather than building a validator that could
hang:

<!-- verify: raises SchemaError -->

```python
from probatio import from_json_schema

from_json_schema({"type": "string", "pattern": "(a+)+$"})
```

The same goes for an ambiguous repeat hidden behind an inner group or an
optional part (`((a|a))+`, `(a(?:a)?)+`), and for a chain of three or more runs
that can each take the separator after them (`\w+c\w+c\w+$`; anchored with
`^` it takes four). Python syntax that JSON Schema's ECMA-262 dialect does not
have, and that changes how the rest of the pattern reads, is refused outright:
an inline comment `(?#...)`, a conditional `(?(1)...)`, a named backreference
`(?P=name)`, an atomic group `(?>...)`, the verbose flag `(?x)`, and the Unicode
flag `(?u:...)`. An inline `(?i)` and a named group `(?P<name>...)` still
decode.

A benign pattern compiles as you would expect:

```python
from probatio import from_json_schema

schema = from_json_schema({"type": "string", "pattern": "^[a-z]+$"})
print(schema("hello"))  # hello
```

:::caution[This is a heuristic, not a proof]
The detector is best effort. It targets the shapes that are known to backtrack
badly: nested unbounded quantifiers, ambiguous repeats, and long chains of
overlapping runs. It does not prove a pattern is safe against every form of
pathological backtracking, and a pattern crafted to slip past it can still be
slow to match. Treat it as a strong guard against the common case, not a
guarantee. If you need one, cap the length of the strings you validate, or run
the validation where you can time it out.
:::

The trust boundary is the `from_json_schema` path, and only that path. A
`Match` pattern you write in Python is _not_ checked. That matches voluptuous:
a developer-written regex is the developer's responsibility. If you compile a
pattern from input you do not trust, screen it yourself before handing it to
`Match`.

## Recursion and stack exhaustion

Two recursive shapes can drive Probatio into the Python stack: a deeply nested
schema document, and deeply nested data validated against a recursive schema.
A naive recursive walk turns either into a `RecursionError`, which is an
unhandled crash. Probatio guards both.

A JSON Schema document nested past a fixed depth is refused while decoding:

<!-- verify: raises SchemaError -->

```python
from probatio import from_json_schema


def nest(levels):
    root = {"type": "object", "properties": {}}
    cursor = root
    for _ in range(levels):
        child = {"type": "object", "properties": {}}
        cursor["properties"]["x"] = child
        cursor = child
    return root


from_json_schema(nest(500))
```

On the data side, `Self` lets a schema validate a recursive structure, like a
tree. Feed it data nested deeper than the recursion guard allows, and it raises
a clean `Invalid`, not a `RecursionError`. The path of that error points to
where the recursion starts, not to the level where the guard gave up:

```python
from probatio import Schema, Self, Invalid

schema = Schema({"value": int, "children": [Self]})

# A normal tree validates fine.
ok = {"value": 1, "children": [{"value": 2, "children": []}]}
print(schema(ok))  # {'value': 1, 'children': [{'value': 2, 'children': []}]}


def deep(levels):
    node = {"value": 0, "children": []}
    for _ in range(levels):
        node = {"value": 0, "children": [node]}
    return node


try:
    schema(deep(5000))
except Invalid as err:
    print(err.error_message)  # data is nested too deeply for this recursive schema
```

The result is the same in both directions: a depth that would crash the process
becomes a normal, catchable error instead.

## Parsing stays with you

Probatio validates parsed Python objects; it never parses a document itself. That
keeps a whole class of parser vulnerabilities out of the library, but it also puts
the choice of parser on you. Parse untrusted YAML with a safe loader (PyYAML's
`yaml.safe_load`, not `yaml.load`) so a hostile document cannot construct
arbitrary Python objects, then hand the result to the schema.

<!-- verify: skip -->

```python
import yaml
from probatio import Schema, Required

schema = Schema({Required("name"): str, Required("port"): int})
schema(yaml.safe_load("name: app\nport: 8080"))  # {'name': 'app', 'port': 8080}
```

## Keeping secrets out of error output

Configuration often carries credentials: a password, an API token, a private key.
Wrap the key in `Secret`, and a validation failure under it is redacted: the error
still reports the path and its `code`, but the message is the generic
`not a valid value`, and `humanize_error` shows `<redacted>` instead of the
offending value. A rejected credential does not leak into a rendered error, a log
line, or a stack trace.

```python
from probatio import Schema, Required, Secret
from probatio.humanize import humanize_error
from probatio.error import MultipleInvalid

schema = Schema({Required(Secret("api_token")): str, Required("host"): str})
data = {"api_token": 12345, "host": "example.com"}
try:
    schema(data)
except MultipleInvalid as err:
    print(humanize_error(data, err))
    # not a valid value at 'api_token'. Got <redacted>
```

The message is generic on purpose. A validator's own message often quotes the
value (`contains duplicate items: [...]`, a "did you mean" hint one typo away
from it, the `ValueError` a failed `Coerce` chains), so the whole error is
scrubbed when it is marked: the message, `placeholders`, `context`, any notes,
and the chained `__cause__` and `__context__`. What stays is `path`, `code`, and
`error_type`, so a client still learns which field failed and what kind of check
rejected it. The path is the one part that can still come from the value: when a
secret holds a structure, an error inside it is reported at the keys and indices
that lead there (`tokens.prod` for a bad entry in a `Secret("tokens")` mapping).
Keep secret material in values, not in the keys of a secret mapping. A missing
required secret key keeps `required key not provided`, or the marker's own `msg`,
since neither quotes a value. It is still flagged secret, so `humanize_error`
shows `<redacted>`: the data you hand it may hold the value under that key (an
alias that refused its canonical name, or an earlier step that removed it).

The redaction is targeted: only errors under the secret key are scrubbed, a
sibling field's value still renders. Each redacted error also carries a `secret`
flag (on the error and in `as_dict()`), so a consumer building its own output from
the input data can redact the same values.

An error on a container that holds a secret key (a check across fields in an
`All`, a `Length` on the parent mapping) is not under that key, so its message
stays as written. When `humanize_error` prints that container as the offending
value, it shows `<redacted>` for the value of every key the schema marks `Secret`,
at any depth. It matches by key, across the whole schema: a plain key that shares
its name with a secret key elsewhere in the same schema is masked in that printout
too. The keys are read from the schema's `schema` attribute on the first failed
validation, so a subclass that replaces that attribute after the schema is built
loses the masking with it. The masking reads mappings, lists, tuples and sets, and
objects by their attributes: one that holds a secret is shown as `<redacted>`
whole. So is any other collection that holds one, a `deque` for example. An
error whose path passes a secret key shows `<redacted>` as well, also when a
validator next to the mapping raised it with a path of its own. A rejected key
that is a near miss of a secret key (`passwrd`) keeps its "did you mean" hint and
shows `<redacted>` for its value too. That follows the hint: it applies when
the hint names a key marked `Secret` anywhere in the schema, and only the first
20 errors of one validation that can carry a hint get one, a rejected value of
`In` counted with the rejected keys. Two messages quote a piece of the input
themselves: `Unique` (and JSON Schema `uniqueItems`) lists the duplicates, and
`Unordered` names the item it could not place. A quoted item that holds a secret
is masked the same way, in the message and in `placeholders`, where its masked
text takes the place of the value. A validator of your own that places such an
error at a secret key by hand is followed through the errors it is raised from;
an `Any` with a `msg` keeps neither the path nor the original error, so a quote
it copies from one is yours to mask. It is best
effort for objects: one whose `repr` reaches a secret some other way (a slot on a class that is no dataclass, a property) is yours to mask. The `secret` flag stays off for such an error, since the error itself quotes
nothing; a consumer printing the container from the input data needs to mask it
on its own.

The masking of a container, and of the items a message quotes, happens in
`Schema`: it is the schema that knows its secret keys and marks a failed
validation with them. A validator called on its own (an `All`, `Any` or
`Unordered` that is not wrapped in a `Schema`) still scrubs an error raised under
a `Secret` key, since the mapping does that itself. Its other errors go without
the mark, so `humanize_error` prints the container they are about as it is, with
the value of a secret key in it. Wrap such a validator in a `Schema` to have
those keys masked. The wrapping adds nothing by itself: the masking goes by the
keys marked `Secret`, so a value that sits under no such key (a bare string, for
example) is not masked either way.

The threat model is deliberately narrow: `Secret` covers validation error output,
the place a schema library controls. It does not reach values you log yourself
elsewhere, and it does not encrypt or mask data at rest. The validated value
passes through unchanged; if you also need to keep it out of your own log lines,
wrap it in your own carrier after validation.

## Reporting a vulnerability

Found something that looks like a security issue? Please
[report it privately](https://github.com/frenck/probatio/security/advisories/new)
through GitHub's private vulnerability reporting, not as a public issue. That
gives a fix time to land before the details are out in the open.

The full policy lives in
[`SECURITY.md`](https://github.com/frenck/probatio/blob/main/.github/SECURITY.md):
the disclosure timeline, what to include in a report, and an email fallback if
you cannot use GitHub's reporting flow.
