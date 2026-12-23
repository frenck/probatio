"""Atheris harness: fuzz the untrusted-input JSON Schema decoder.

``from_json_schema`` and ``from_openapi`` build a validator from a JSON Schema
document that may come from an untrusted source. The contract is strict: a
malformed or hostile schema must be refused with a clean ``SchemaError`` (never a
raw ``TypeError``/``KeyError``/``RecursionError`` and never a hang), and the
validator it builds must, on any input, only ever raise ``Invalid``. This harness
drives a structured generator of JSON-Schema-shaped documents at the decoder and
treats any other escaping exception as a crash.

Most keywords get the kind of value they expect (a subschema, a list of them, a
number, a pattern, a reference), so a document gets past the first type check
and into the code behind it; now and then one gets an arbitrary value instead.
The value validated is sometimes nested hundreds of levels deep, which is what
a recursive ``$ref`` has to survive.

A hang shows as a libFuzzer timeout, so run this with ``-timeout`` set to a few
seconds, as the ``Fuzz`` workflow and ``just fuzz`` do.

Run locally (needs the ``atheris`` package):
    python fuzz/fuzz_from_json_schema.py -timeout=25
"""

import sys

import atheris

with atheris.instrument_imports():
    from probatio import Invalid, SchemaError
    from probatio.codecs import from_json_schema, from_openapi

# The real keyword/type/format vocabulary, so the fuzzer explores actual decode
# paths instead of bouncing off "unknown keyword" early.
_KEYWORDS = [
    "type",
    "properties",
    "required",
    "items",
    "prefixItems",
    "enum",
    "const",
    "anyOf",
    "allOf",
    "oneOf",
    "not",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "contains",
    "minContains",
    "maxContains",
    "minProperties",
    "maxProperties",
    "additionalProperties",
    "format",
    "contentEncoding",
    "writeOnly",
    "nullable",
    "default",
    "$ref",
    "patternProperties",
    "propertyNames",
    "if",
    "then",
    "else",
    "$defs",
]
_TYPES = ["object", "array", "string", "integer", "number", "boolean", "null"]
_FORMATS = [
    "email",
    "uri",
    "ipv4",
    "ipv6",
    "uuid",
    "hostname",
    "date",
    "date-time",
    "time",
    "byte",
    "unknown",
]


# What each keyword expects, so most of a fuzzed document is well-formed enough
# to reach the code behind the keyword.
_SUBSCHEMA = {
    "items",
    "not",
    "contains",
    "additionalProperties",
    "propertyNames",
    "if",
    "then",
    "else",
}
_SUBSCHEMA_LISTS = {"anyOf", "allOf", "oneOf", "prefixItems"}
_SUBSCHEMA_MAPS = {"properties", "patternProperties", "$defs"}
_NUMERIC = {
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minContains",
    "maxContains",
    "minProperties",
    "maxProperties",
}
_NAMES = ["a", "b", "next", "", "a/b", "~"]
_REFS = [
    "#",
    "#/$defs/a",
    "#/$defs/b",
    "#/properties/a",
    "#/properties/next",
    "#/items",
    "#/anyOf/0",
    "#/$defs/a/properties/a",
    "#/~0",
    "#/~1",
    "a",
    "",
]
_NUMBERS = [
    0,
    1,
    -1,
    2,
    3,
    1000,
    2**31,
    2**64,
    10**400,
    0.5,
    -0.0,
    1e308,
    float("inf"),
    float("nan"),
    True,
]
# Pattern syntax in whole tokens, with the counts and escapes that once got a
# pattern past the decoder as something other than a ``SchemaError``.
_REGEX = [
    "a",
    "b",
    "(",
    ")",
    "(?:",
    "(?=",
    "|",
    "*",
    "+",
    "?",
    "{2}",
    "{1,3}",
    "{",
    "}",
    "[",
    "]",
    "[^",
    r"\]",
    r"\d",
    r"\w",
    r"\s",
    ".",
    "^",
    "$",
    r"\1",
    "{4294967296}",
    "(?i)",
    "(?u)",
    r"\x4",
    "\\",
]

# How deep the value for a recursive schema may nest: past the recursion guard's
# budget, and past what the interpreter's own stack takes.
_MAX_VALUE_DEPTH = 400


def _regex(fdp):
    """Build a pattern-shaped string."""
    count = fdp.ConsumeIntInRange(1, 10)
    return "".join(fdp.PickValueInList(_REGEX) for _ in range(count))


def _keyword_value(fdp, key, depth):
    """Build the kind of value ``key`` expects."""
    if key in _SUBSCHEMA:
        return _schema(fdp, depth - 1)
    if key in _SUBSCHEMA_LISTS:
        return [_schema(fdp, depth - 1) for _ in range(fdp.ConsumeIntInRange(0, 3))]
    if key in _SUBSCHEMA_MAPS:
        named = {}
        for _ in range(fdp.ConsumeIntInRange(0, 3)):
            name = _regex(fdp) if key == "patternProperties" else None
            named[name or fdp.PickValueInList(_NAMES)] = _schema(fdp, depth - 1)
        return named
    if key in _NUMERIC:
        return fdp.PickValueInList(_NUMBERS)
    if key == "type":
        if fdp.ConsumeBool():
            return fdp.PickValueInList(_TYPES)
        return [fdp.PickValueInList(_TYPES) for _ in range(fdp.ConsumeIntInRange(0, 3))]
    if key == "pattern":
        return _regex(fdp)
    if key == "$ref":
        return fdp.PickValueInList(_REFS)
    if key == "format":
        return fdp.PickValueInList(_FORMATS)
    if key == "required":
        return [fdp.PickValueInList(_NAMES) for _ in range(fdp.ConsumeIntInRange(0, 3))]
    if key == "enum":
        return [_build(fdp, 2) for _ in range(fdp.ConsumeIntInRange(0, 3))]

    return _build(fdp, 2)


def _schema(fdp, depth):
    """Build a schema whose keywords mostly carry the kind of value they expect."""
    if depth <= 0 or not fdp.remaining_bytes():
        leaves = [
            True,
            False,
            {},
            {"type": "object"},
            {"$ref": "#"},
            {"$ref": "#/$defs/a"},
        ]
        return fdp.PickValueInList(leaves)

    node = {}
    for _ in range(fdp.ConsumeIntInRange(0, 6)):
        key = fdp.PickValueInList(_KEYWORDS)

        # Now and then the wrong kind of value, which the decoder must refuse.
        if fdp.ConsumeIntInRange(0, 11) == 0:
            node[key] = _build(fdp, 2)
        else:
            node[key] = _keyword_value(fdp, key, depth)

    return node


def _build(fdp, depth):
    """Build a JSON-Schema-shaped value from the fuzzer's bytes."""
    if depth <= 0 or not fdp.remaining_bytes():
        return fdp.PickValueInList([None, True, 0, "x", []])

    choice = fdp.ConsumeIntInRange(0, 7)
    if choice == 0:
        node = {}
        for _ in range(fdp.ConsumeIntInRange(0, 4)):
            node[fdp.PickValueInList(_KEYWORDS)] = _build(fdp, depth - 1)
        return node
    if choice == 1:
        return fdp.PickValueInList(_TYPES)
    if choice == 2:
        return fdp.PickValueInList(_FORMATS)
    if choice == 3:
        return [_build(fdp, depth - 1) for _ in range(fdp.ConsumeIntInRange(0, 3))]
    if choice == 4:
        return fdp.ConsumeIntInRange(-5, 1000)
    if choice == 5:
        return fdp.ConsumeBool()
    if choice == 6:
        return fdp.ConsumeUnicodeNoSurrogates(8)
    return fdp.ConsumeRegularFloat()


def _references(node):
    """Count the ``$ref`` keywords in a document."""
    if isinstance(node, dict):
        own = 1 if "$ref" in node else 0
        return own + sum(_references(child) for child in node.values())
    if isinstance(node, list):
        return sum(_references(child) for child in node)
    return 0


def _value(fdp, node):
    """Build the value to validate, sometimes nested far deeper than any stack."""
    value = _build(fdp, 4)

    # A document that reaches itself along two references validates a nested
    # value once per way down, which doubles with every level. That cost is
    # the document's own and a known one, so deep values are kept for the
    # documents with a single way down, where they test the recursion guard.
    if fdp.ConsumeBool() or _references(node) > 1:
        return value

    # One chain through a fuzzed key, or through a list, around a fuzzed core.
    key = fdp.PickValueInList(_NAMES)
    as_list = fdp.ConsumeBool()
    for _ in range(fdp.ConsumeIntInRange(0, _MAX_VALUE_DEPTH)):
        value = [value] if as_list else {key: value}

    return value


def TestOneInput(data: bytes) -> None:  # noqa: N802 (atheris entry point)
    """Decode a fuzzed schema and validate a fuzzed value through it."""
    fdp = atheris.FuzzedDataProvider(data)
    node = _schema(fdp, 4) if fdp.ConsumeBool() else _build(fdp, 5)
    decoder = from_openapi if fdp.ConsumeBool() else from_json_schema

    try:
        schema = decoder(node)
    except SchemaError:
        return  # A refused schema is correct behavior, not a bug.

    # Any non-SchemaError from the decoder propagates here and is a real crash.
    try:
        schema(_value(fdp, node))
    except Invalid:
        return  # A rejected value is correct; any other exception is a crash.


def main() -> None:
    """Set up and run the fuzzer."""
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
