"""The validator classes the JSON Schema decoder builds.

Where no probatio validator carries a keyword's exact JSON Schema meaning,
``from_json_schema`` builds one of these instead. The encoders render each back to
the keyword it came from (see ``decoded_renderer`` in ``_shared``). They import
neither the encoder nor the decoder, so both of those can import them.
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
from contextvars import ContextVar
from fractions import Fraction
from typing import Any

from probatio._compile import recursion_guard
from probatio.codecs._shared import compile_ecma_pattern
from probatio.error import (
    ContainsInvalid,
    Invalid,
    LengthInvalid,
    MatchInvalid,
    MultipleInvalid,
    MultipleOfInvalid,
    SequenceTypeInvalid,
)
from probatio.schema import Schema


def _iso_parsable(value: str) -> str:
    """Normalize an RFC 3339 string for ``fromisoformat``.

    RFC 3339 allows a lowercase ``z`` suffix; ``fromisoformat`` accepts only the
    uppercase form, so the suffix is normalized before parsing.
    """
    return value[:-1] + "Z" if value.endswith("z") else value


class _JsonDateTime:
    """Decode of ``format: date-time``: an RFC 3339 timestamp.

    ``Datetime()`` validates one ``strptime`` format (fractional seconds and a
    literal ``Z`` both mandatory), which rejects most valid RFC 3339 timestamps:
    ``2024-01-01T00:00:00Z``, any numeric UTC offset. The decoded validator
    parses with ``fromisoformat`` instead, which accepts the RFC 3339 forms
    (``Z`` or an offset, any fraction length, lowercase markers). A timestamp
    without an offset is accepted too: the spec requires one, but probatio's own
    temporal validators treat naive timestamps as valid, and rejecting them
    would surprise more than it protects.
    """

    __probatio_json_format__ = "date-time"

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return "JsonDateTime()"

    def __call__(self, value: Any) -> Any:
        """Return the value if it is an RFC 3339 timestamp, else raise Invalid."""
        # ``fromisoformat`` also accepts a bare date, which ``date-time``
        # forbids, so the date/time separator at position 10 is checked first.
        ok = isinstance(value, str) and len(value) > 10 and value[10] in "Tt"
        if ok:
            try:
                dt.datetime.fromisoformat(_iso_parsable(value))
            except ValueError:
                ok = False
        if not ok:
            raise Invalid(translation_key="expected_iso_datetime")
        return value


class _JsonTime:
    """Decode of ``format: time``: an RFC 3339 time of day.

    ``Time()`` validates ``%H:%M:%S`` only, rejecting fractional seconds and UTC
    offsets that are valid per the spec. The decoded validator parses with
    ``fromisoformat`` and requires at least ``HH:MM:SS`` (the spec's
    partial-time; ``fromisoformat`` alone would accept ``14:30``). As with
    ``date-time``, the offset stays optional.
    """

    __probatio_json_format__ = "time"

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return "JsonTime()"

    def __call__(self, value: Any) -> Any:
        """Return the value if it is an RFC 3339 time, else raise Invalid."""
        ok = isinstance(value, str) and len(value) >= 8
        if ok:
            try:
                dt.time.fromisoformat(_iso_parsable(value))
            except ValueError:
                ok = False
        if not ok:
            raise Invalid(translation_key="expected_iso_time")
        return value


class _JsonNumberType:
    """Decode of ``type: integer``/``number`` under the JSON data model.

    Python's ``bool`` subclasses ``int``, so a plain type check accepts ``True``
    as an integer and rejects ``1.0``, both against the spec: JSON has no
    boolean-as-number, and Draft 2020-12 defines ``integer`` as any number with
    a zero fractional part.
    """

    def __init__(self, *, integer: bool) -> None:
        """Remember whether the fractional part must be zero (read as ``.integer``)."""
        self.integer = integer

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return "JsonInteger()" if self.integer else "JsonNumber()"

    def __call__(self, value: Any) -> Any:
        """Return the value if it is a JSON number (an integer when required)."""
        bad = isinstance(value, bool) or not isinstance(value, int | float)
        if not bad and self.integer and isinstance(value, float):
            bad = not value.is_integer()
        if bad:
            raise Invalid(
                translation_key="expected_type",
                placeholders={"expected": "integer" if self.integer else "number"},
            )
        return value


_JSON_INTEGER = _JsonNumberType(integer=True)


_JSON_NUMBER = _JsonNumberType(integer=False)


# What every reference validated so far made of each value it was given, keyed by
# the identity of both (see ``_DeferredRef``). Set by the outermost reference a
# validation reaches and dropped when that one returns, so it never outlives one
# validation; ``None`` outside of one.
_REF_OUTCOMES: ContextVar[dict[tuple[int, int], Any] | None] = ContextVar(
    "probatio_ref_outcomes",
    default=None,
)


# The outcome of a reference still validating its value. Meeting it again means
# the reference came back to the same value without taking a step into the data:
# a loop that never ends.
_IN_PROGRESS = object()


# How much of a remembered failure's message a repeat of it carries. A ``oneOf``
# joins the messages of its failing branches, so a document whose branches name
# the same definition twice, level after level, would double the message with
# every level if each repeat carried all of it.
_REPEATED_MESSAGE_LIMIT = 1000


class _RefFailure:
    """A reference's rejection of a value, kept to answer a repeat of it.

    The rejection is raised afresh for every repeat, never the original: an error
    grows its path as it travels up the schema, and the repeat travels its own
    way. So the path is copied while it is still relative to the reference.
    """

    __slots__ = ("data", "error", "path")

    def __init__(self, data: Any, error: Invalid) -> None:
        """Keep the value (alive, so its identity is not reused) and the error."""
        self.data = data
        self.error = error
        self.path = list(error.path)

    def repeat(self) -> Invalid:
        """Build a fresh error that says what the original said, where it said it."""
        error = self.error
        message = error.msg
        if len(message) > _REPEATED_MESSAGE_LIMIT:
            message = message[: _REPEATED_MESSAGE_LIMIT - 3] + "..."

        repeated = Invalid(
            message,
            path=self.path,
            error_type=error.error_type,
            code=error.code,
            context=dict(error.context),
            translation_key=error.translation_key,
            placeholders=dict(error.placeholders),
        )
        if error.secret:
            repeated.secret = True
        return repeated


class _DeferredRef:
    """A placeholder for a ``$ref``, resolved once its target schema is built.

    Every ``$ref`` decodes to one, so a recursive reference (a ``$ref`` met while
    its own target is still being built) binds to the *referenced node*, not the
    document root. Its ``schema`` is always set before any validation runs.
    ``pointer`` is the ``$ref`` it was decoded from, which ``to_json_schema``
    names the definition it writes back after.
    """

    # Validating a ``$ref`` can re-enter the same schema, so the code generator must
    # not compile a mapping that can reach one: a deep failure would make every
    # level bail to the interpreted engine and re-validate its whole subtree, an
    # exponential cascade. This marks the value so ``probatio._codegen`` leaves such
    # a mapping interpreted, the same way ``Self`` recursion is left interpreted.
    # Every reference carries it, not only one that closes a loop: a chain of
    # references nests one schema in the next just as deeply, and cascades the same
    # way on a failure at its far end.
    _probatio_recursive_ref = True

    def __init__(self, pointer: str) -> None:
        """Start unresolved; ``schema`` is filled in when the target finishes."""
        self.pointer = pointer
        self.schema: Schema | None = None

    def __call__(self, data: Any) -> Any:
        """Validate ``data`` against the resolved target schema, depth-guarded.

        A recursive ``$ref`` (a linked list or tree in the schema) recurses here,
        so it shares the same depth guard as ``Self``: deep or cyclic attacker
        data raises a clean ``Invalid`` instead of a ``RecursionError``.

        The guard bounds depth, not breadth. A document can send one value to one
        definition many times over: definitions that each name the next one twice
        under an ``allOf``, ``anyOf`` or ``oneOf`` double the work with every level.
        So within one validation, each reference validates each value once, and a
        repeat answers from that outcome. A repeat while the first is still running
        is a reference that came back to its value without a step into the data,
        which JSON Schema calls an infinite loop; it is rejected like data nested
        too deeply, the same answer such a loop gets from the depth guard.
        """
        if self.schema is None:  # pragma: no cover - set before validation
            message = "unresolved schema reference"
            raise RuntimeError(message)

        outcomes = _REF_OUTCOMES.get()
        if outcomes is None:
            return self._validate_outermost(data)

        key = (id(self), id(data))
        outcome = outcomes.get(key)
        if outcome is not None:
            return _repeat(outcome)

        with recursion_guard():
            outcomes[key] = _IN_PROGRESS
            try:
                output = self.schema(data)
            except Invalid as error:
                outcomes[key] = _RefFailure(data, error)
                raise
            except BaseException:
                # Not an outcome of the data: whoever catches this may try again.
                del outcomes[key]
                raise

        # An acceptance is kept as the value with its output, so the value stays
        # alive and its identity is not reused for another one while this
        # validation runs. The output is filed too: an ``allOf`` hands it on to its
        # next branch, and validating it again changes nothing, since a decoded
        # schema only checks a value and fills in defaults the output already has.
        outcomes[key] = (data, output)
        if output is not data:
            outcomes.setdefault((id(self), id(output)), (output, output))
        return output

    def _validate_outermost(self, data: Any) -> Any:
        """Validate as the first reference of a validation, which owns the outcomes.

        Kept out of ``__call__`` so the recursion below runs with the outcomes
        already set, and pays no extra frame per level.
        """
        outcomes: dict[tuple[int, int], Any] = {}
        token = _REF_OUTCOMES.set(outcomes)
        try:
            return self(data)
        finally:
            _REF_OUTCOMES.reset(token)
            # The outcomes hold the values, outputs and errors of the whole
            # validation, and an error's traceback holds the frames that hold
            # this dict; emptied, that cycle frees right away.
            outcomes.clear()


def _repeat(outcome: Any) -> Any:
    """Answer a repeated reference from the outcome of its first run."""
    if outcome is _IN_PROGRESS:
        raise Invalid(translation_key="recursion_too_deep")

    if type(outcome) is _RefFailure:
        raise outcome.repeat()
    # An acceptance: the value and the output it was accepted as.
    return outcome[1]


def _json_equal(a: Any, b: Any) -> bool:
    """Equality under JSON's type model: a boolean is never equal to a number.

    Python's ``==`` conflates them (``1 == True``), so a decoded ``enum`` or
    ``const`` would accept booleans for numbers and the reverse, against the
    JSON data model. Numbers still compare across int/float (``1 == 1.0``),
    which matches the spec. Containers compare element-wise so a nested boolean
    stays distinct too.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    # The value side can be a hostile subclass whose __len__, __iter__,
    # __getitem__, or key equality raises, so the container walks are guarded
    # just like the plain equality: any failure is a mismatch, never a leak.
    try:
        if isinstance(a, list) and isinstance(b, list):
            return len(a) == len(b) and all(map(_json_equal, a, b))
        if isinstance(a, dict) and isinstance(b, dict):
            return a.keys() == b.keys() and all(
                _json_equal(item, b[key]) for key, item in a.items()
            )
        return bool(a == b)
    except Exception:  # noqa: BLE001 - the value's dunders are user code; never leak
        return False


class _JsonConst:
    """Decode of ``const`` holding a number or boolean: JSON-strict equality."""

    def __init__(self, value: Any) -> None:
        """Store the value the input must equal (read as ``.value``)."""
        self.value = value

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return f"JsonConst({self.value!r})"

    def __call__(self, value: Any) -> Any:
        """Return the value if it JSON-equals the const, else raise Invalid."""
        if not _json_equal(value, self.value):
            raise Invalid(
                translation_key="value_not_equal",
                placeholders={"target": self.value},
            )
        return value


class _JsonEnum:
    """Decode of ``enum`` holding numbers or booleans: JSON-strict membership."""

    def __init__(self, values: list[Any]) -> None:
        """Store the allowed members (read as ``.values``)."""
        self.values = values

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return f"JsonEnum({self.values!r})"

    def __call__(self, value: Any) -> Any:
        """Return the value if a member JSON-equals it, else raise Invalid."""
        if not any(_json_equal(value, member) for member in self.values):
            raise Invalid(
                translation_key="value_one_of",
                placeholders={"values": self.values},
            )
        return value


class _Not:
    """Decode of JSON Schema ``not``: accept a value only if the subschema rejects it."""

    def __init__(self, subschema: Any) -> None:
        """Compile the subschema the value must NOT match."""
        # Kept raw (unwrapped) so the encoder can re-emit ``{"not": ...}``.
        self.subschema = subschema
        self._schema = Schema(subschema)

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return f"Not({self._schema.schema!r})"

    def __probatio_child_schemas__(self) -> tuple[Any, ...]:
        """Return the raw child schema, so the code generator can see a ``$ref`` in it."""
        return (self.subschema,)

    def __call__(self, value: Any) -> Any:
        """Return the value if the subschema rejects it, else raise Invalid."""
        try:
            self._schema(value)
        except Invalid:
            return value

        raise Invalid(translation_key="must_not_match_not_schema")


class _JsonPattern:
    r"""Decode of JSON Schema ``pattern``: an unanchored search, not a match.

    JSON Schema defines ``pattern`` as "the regular expression matches somewhere
    in the string", the semantics of ``re.search``. ``Match`` mirrors voluptuous
    and uses ``re.match``, which is anchored at the start, so decoding a pattern
    to it rejected values the document allows. On its own that only narrowed, and
    went unnoticed; under ``not`` it inverted into a widening, accepting exactly
    what the document forbids.

    The pattern is ECMA-262, so it is compiled to read the ECMA way (see
    ``compile_ecma_pattern``): its ``\d`` takes ASCII digits only, as every JSON
    Schema validator's does. ``source`` keeps it as written, so the encoder can
    re-emit it unanchored and the round trip keeps its meaning.
    """

    def __init__(self, pattern: str) -> None:
        """Compile the pattern (already vetted by ``_safe_pattern``)."""
        self.source = pattern
        self.pattern = compile_ecma_pattern(pattern)

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return f"JsonPattern({self.source!r})"

    def __call__(self, value: Any) -> Any:
        """Return the value if the pattern is found anywhere in it."""
        try:
            found = self.pattern.search(value)
        except TypeError as exc:  # pragma: no cover - scoped to strings already
            # Unreachable: both construction sites sit behind a string check now.
            # Kept so the class cannot leak a raw TypeError if that ever changes.
            raise MatchInvalid(translation_key="expected_string") from exc

        if not found:
            raise MatchInvalid(translation_key="does_not_match_pattern")

        return value


def _unique_key(value: Any) -> Any:
    """Reduce a JSON value to a hashable key with JSON equality semantics.

    Lists and objects (unhashable in Python, but comparable JSON values) are
    frozen recursively. Booleans are tagged so they stay distinct from ``1``
    and ``0``; plain numbers keep Python's cross-type equality (``1 == 1.0``),
    both as JSON equality demands. Anything that is not a JSON value falls
    through unfrozen; an unhashable one is reported by the caller.
    """
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, list):
        return ("list", tuple(_unique_key(item) for item in value))
    if isinstance(value, dict):
        return (
            "dict",
            frozenset((key, _unique_key(item)) for key, item in value.items()),
        )
    return value


class _JsonUnique:
    """Decode of ``uniqueItems``: value-based uniqueness over JSON data.

    ``Unique()`` builds a ``set`` of the items (voluptuous parity), so an array
    of arrays or objects, all valid and comparable JSON, is rejected as
    "unhashable" instead of compared. This validator freezes JSON containers
    into hashable keys first, keeping the check linear. Per the spec the
    keyword only constrains arrays, so any other value passes vacuously.
    """

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return "JsonUnique()"

    def __call__(self, value: Any) -> Any:
        """Return the value if its items are distinct JSON values, else raise."""
        if not isinstance(value, list | tuple):
            return value

        seen: set[Any] = set()
        duplicates: list[Any] = []
        for item in value:
            try:
                key = _unique_key(item)
                new = key not in seen
                if new:
                    seen.add(key)
            except TypeError as exc:
                raise Invalid(
                    translation_key="contains_unhashable_elements",
                    placeholders={"detail": str(exc)},
                ) from exc
            if not new:
                duplicates.append(item)

        if duplicates:
            raise Invalid(
                translation_key="contains_duplicate_items",
                placeholders={"items": duplicates},
            )
        return value


class _JsonPrefixItems:
    """Decode of ``prefixItems``: the positions present, within a length range.

    ``prefixItems`` validates the positions an array has, and says nothing about
    how many it must have. ``tail`` is what ``items`` says about every item past
    them: None when ``items: false`` forbids any (the closed form), otherwise the
    schema each of them must match (``object`` when ``items`` is absent). So any
    length from ``shortest`` up to ``longest`` is valid, ``longest`` being None
    when nothing caps an open array. One validator holds each position's schema,
    compiled once, so decoding costs time linear in the number of positions
    however the bounds fall. Like the plain array decode it takes a list only,
    not a tuple.
    """

    def __init__(
        self,
        validators: list[Any],
        shortest: int,
        longest: int | None,
        tail: Any = None,
    ) -> None:
        """Compile one schema per position, and the tail, and store the length range."""
        # Kept raw (unwrapped) so the encoder can re-emit ``prefixItems`` and
        # ``items``.
        self.validators = validators
        self.shortest = shortest
        self.longest = longest
        self.tail = tail
        self._schemas = [Schema(validator) for validator in validators]
        self._tail = None if tail is None else Schema(tail)

    def __repr__(self) -> str:
        """Render readably for error paths."""
        tail = "" if self.tail is None else f", tail={self.tail!r}"
        return (
            f"JsonPrefixItems({self.validators!r}, "
            f"shortest={self.shortest}, longest={self.longest}{tail})"
        )

    def __probatio_child_schemas__(self) -> tuple[Any, ...]:
        """Return the raw position and tail schemas, so the code generator can see a ``$ref``."""
        if self.tail is None:
            return tuple(self.validators)

        return (*self.validators, self.tail)

    def __call__(self, value: Any) -> Any:
        """Return the list if its length is in range and each item is valid."""
        if not isinstance(value, list):
            raise SequenceTypeInvalid(
                translation_key="expected_sequence",
                placeholders={"expected": "list"},
            )

        if len(value) < self.shortest:
            raise LengthInvalid(
                translation_key="length_min",
                placeholders={"min": self.shortest},
            )
        if self.longest is not None and len(value) > self.longest:
            raise LengthInvalid(
                translation_key="length_max",
                placeholders={"max": self.longest},
            )

        # A closed array never gets past the positions: ``longest`` caps it there.
        tail = () if self._tail is None else itertools.repeat(self._tail)
        schemas = itertools.chain(self._schemas, tail)
        result = []
        errors: list[Invalid] = []
        try:
            for index, (schema, item) in enumerate(zip(schemas, value, strict=False)):
                try:
                    result.append(schema(item))
                except MultipleInvalid as exc:
                    # ``prepend`` reaches every wrapped error, so the index lands
                    # on each of them.
                    exc.prepend([index])
                    errors.extend(exc.errors)

            if errors:
                # A copy, so emptying the list below leaves ``args`` intact.
                raise MultipleInvalid(list(errors))

            return result
        finally:
            # On every way out; see ``Invalid``.
            errors.clear()


def _is_multiple(value: float, factor: float) -> bool:
    """Whether ``value`` divided by a fractional ``factor`` is an integer.

    Asked the way JSON Schema validators ask it (the ``jsonschema`` package, and
    Ajv by default): divide in binary floating point, and see whether the
    quotient comes out whole. A quotient too large for a float is settled
    exactly, on the binary values, as ``jsonschema`` settles it.

    That turns away some values that are multiples as written: ``0.1`` has no
    exact binary form, so ``0.3 / 0.1`` comes out a hair short of 3. Accepting
    them would read the keyword more kindly than the validators reading the
    document do, and the document written back out would then turn away values
    this check lets through.
    """
    try:
        quotient = value / factor
    except OverflowError:
        # An integer too large to become a float.
        quotient = math.inf

    if math.isinf(quotient):
        return Fraction(value) % Fraction(factor) == 0

    return quotient.is_integer()


class _JsonMultipleOf:
    """Decode of a fractional ``multipleOf``, like ``0.1``.

    ``MultipleOf`` takes a whole-number factor only. JSON Schema allows any
    factor above zero, so this one asks the question the keyword does, whether
    the quotient is an integer, and asks it the way JSON Schema validators do
    (see ``_is_multiple``). Like ``MultipleOf`` it takes a number only.
    """

    def __init__(self, factor: float) -> None:
        """Store the factor, a finite float above zero (read as ``.factor``)."""
        self.factor = factor

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return f"JsonMultipleOf({self.factor!r})"

    def __call__(self, value: Any) -> Any:
        """Return the value if it is a multiple of the factor, else raise Invalid."""
        placeholders = {"factor": self.factor}
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise MultipleOfInvalid(
                translation_key="value_multiple_of", placeholders=placeholders
            )

        # A subclass may override arithmetic, so the plain number is used: what
        # is compared is the value, never code the value brings along.
        number = (
            int.__int__(value) if isinstance(value, int) else float.__float__(value)
        )
        if isinstance(number, float) and not math.isfinite(number):
            raise MultipleOfInvalid(
                translation_key="value_multiple_of", placeholders=placeholders
            )

        if not _is_multiple(number, self.factor):
            raise MultipleOfInvalid(
                translation_key="value_multiple_of", placeholders=placeholders
            )

        return value


class _WhenType:
    """Apply a subschema only to instances of one JSON type.

    JSON Schema object and array keywords constrain only instances of their own
    type; every other value passes them vacuously. This wrapper carries that
    conditional applicability for a typeless node, so ``properties`` or ``items``
    without a ``type`` is honored on matching instances without rejecting the
    rest.
    """

    def __init__(self, base: type | tuple[type, ...], subschema: Any) -> None:
        """Compile the subschema and remember the instance type it applies to."""
        # Both kept raw (read as ``.base`` and ``.subschema``) so the encoders can
        # re-emit them.
        self.base = base
        self.subschema = subschema
        self._schema = Schema(subschema)

    def __repr__(self) -> str:
        """Render readably for error paths."""
        names = (
            self.base.__name__
            if isinstance(self.base, type)
            else "|".join(base.__name__ for base in self.base)
        )
        return f"WhenType({names}, {self._schema.schema!r})"

    def __probatio_child_schemas__(self) -> tuple[Any, ...]:
        """Return the raw child schema, so the code generator can see a ``$ref`` in it."""
        return (self.subschema,)

    def __call__(self, value: Any) -> Any:
        """Validate instances of the type; pass every other value through."""
        # A JSON boolean is not a string, a number, an array or an object, so it
        # passes vacuously like any other value of the wrong type. Spelled out
        # because Python calls a boolean an ``int`` and JSON does not.
        if isinstance(value, bool) or not isinstance(value, self.base):
            return value
        return self._schema(value)


class _ContainsCount:
    """Require between ``minContains`` and ``maxContains`` items to match a schema."""

    def __init__(self, item_schema: Any, minimum: int, maximum: int | None) -> None:
        """Compile the item schema and store the count bounds."""
        # ``item`` kept raw so the encoder can re-emit ``{"contains": ...}``.
        self.item = item_schema
        self._schema = Schema(item_schema)
        self.minimum = minimum
        self.maximum = maximum

    def __repr__(self) -> str:
        """Render readably for error paths."""
        return f"ContainsCount(min={self.minimum}, max={self.maximum})"

    def __probatio_child_schemas__(self) -> tuple[Any, ...]:
        """Return the raw item schema, so the code generator can see a ``$ref`` in it."""
        return (self.item,)

    def __call__(self, value: Any) -> Any:
        """Return the value if the matching-item count is in range, else raise."""
        try:
            items = list(value)
        except TypeError as exc:  # pragma: no cover - scoped to arrays already
            # Unreachable: both construction sites sit behind a list check now.
            # Kept so the class cannot leak a raw TypeError if that ever changes.
            raise ContainsInvalid(translation_key="not_a_collection") from exc

        count = 0
        for element in items:
            try:
                self._schema(element)
            except Invalid:
                continue
            count += 1

        if count < self.minimum:
            raise ContainsInvalid(
                translation_key="min_contains",
                placeholders={"min": self.minimum},
            )
        if self.maximum is not None and count > self.maximum:
            raise ContainsInvalid(
                translation_key="max_contains",
                placeholders={"max": self.maximum},
            )

        return value
