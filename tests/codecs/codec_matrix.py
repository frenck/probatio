"""Compute the codec completeness matrix, and regenerate its expectations.

Every row in ``codec_rows.ROWS`` is rendered by each encoder, and each rendering
is classified by comparing what the schema accepts against what the document
accepts, over every value in ``codec_rows.BATTERY``:

- ``exact``: the document accepts what the schema accepts, no more, no less;
- ``wider``: the document also accepts values the schema rejects;
- ``NARROWER``: the document rejects values the schema accepts;
- ``NARROWER+wider``: both at once;
- ``open=exact`` / ``open``: the document is ``{}`` (accepts anything), and the
  schema does too, or does not;
- ``raises:X`` / ``doc-error:X``: the encoder, or the reference validator on the
  document, raised ``X``.

Booleans and integral floats do not count toward narrower or wider. Python says
``True == 1`` and ``1.0 == 1``, JSON says those are different types, so a schema
and a document disagreeing on them is the type models disagreeing, not the
encoder.

Each encoder cell also records what ``strict=True`` does: ``ok``, ``refuses``
(a ``SchemaError``), or ``raises:X``. The field list cell is ``rendered``,
``empty`` or ``raises:X``.

Regenerate the expectations after an intended change with
``uv run --no-sync just codec-matrix``. It keeps every reason already named, and
leaves ``"reason": null`` on a cell that is new or newly narrower, so the test
fails until someone names it.
"""

from __future__ import annotations

import copy
import json
import sys
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

import jsonschema
from jsonschema import validators
from openapi_schema_validator import OAS30Validator, OAS31Validator

from probatio import Schema, SchemaError, to_field_list, to_json_schema, to_openapi
from probatio.codecs._shared import compile_ecma_pattern
from tests.codecs.codec_rows import BATTERY, ROWS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

EXPECTATIONS_PATH = Path(__file__).with_name("codec_expectations.json")


def _ecma_pattern_keyword(
    validator: Any, pattern: str, instance: Any, _schema: Any
) -> Iterator[jsonschema.ValidationError]:
    r"""Check ``pattern`` the ECMA-262 way, as a consumer of the document does.

    The reference validators compile a ``pattern`` with Python's ``re``, which
    reads ``\d`` as any Unicode digit and would hide every place the dialects
    part. ``compile_ecma_pattern`` reads it the ECMA way; the decoder tests pin
    it against what node measures.
    """
    if validator.is_type(instance, "string") and not compile_ecma_pattern(
        pattern
    ).search(instance):
        yield jsonschema.ValidationError(f"{instance!r} does not match {pattern!r}")


def _reading_ecma_patterns(validator_class: Any) -> Any:
    """The validator class, with its ``pattern`` keyword read the ECMA way."""
    return validators.extend(validator_class, {"pattern": _ecma_pattern_keyword})


# Each encoder cell: the encoder, the reference validator for what it emits, and
# the keyword arguments that select the dialect. Format assertion stays off (the
# validators' default), so an advisory ``format`` never rejects a value.
ENCODERS: dict[str, tuple[Callable[..., Any], Any, dict[str, str]]] = {
    "json_schema": (
        to_json_schema,
        _reading_ecma_patterns(jsonschema.Draft202012Validator),
        {},
    ),
    "openapi_3.0": (
        to_openapi,
        _reading_ecma_patterns(OAS30Validator),
        {"openapi_version": "3.0"},
    ),
    "openapi_3.1": (
        to_openapi,
        _reading_ecma_patterns(OAS31Validator),
        {"openapi_version": "3.1.0"},
    ),
}

NARROWER_CLASSES = frozenset({"NARROWER", "NARROWER+wider"})

# Why a document may be narrower than its schema. A closed set: a narrower cell
# that fits none of these is an encoder bug, not a new reason. The codec
# coverage reference page prints these as its legend, so they are written for
# a reader of the docs.
REASONS = {
    "converts": "The schema converts another type into the rendered one (`Coerce(int)` takes `'8080'`, `Clamp(0, 10)` takes `15`); the document asks for the converted form.",
    "parses": "The schema parses into a Python object and its parser takes more forms than the one the document describes.",
    "second-spelling": "The schema takes a spelled-out form next to the plain one (`'75%'` next to `75`); the document renders the plain one.",
    "json-equality": "Python equality matches across types (`True == 1`); the document compares JSON values, which do not.",
    "regex-dialect": "Python's `re` reads `\\d`, `\\w`, `.` and `$` more broadly than ECMA-262 (`\\d` takes `'٣'`, `$` a final line break); the document asks for the form senders use.",
    "parameter-hint": "The schema is a plain callable; the document renders its parameter hint, which the callable does not enforce.",
    "uncalled-factory": "A validator factory passed uncalled accepts anything; the document renders the validator it would build.",
    "declared-type": "The document renders a container type as declared; the schema does not check the items, or takes any collection.",
}


def row_id(name: str, label: str) -> str:
    """The id a row is keyed by in the expectations file."""
    return f"{name} :: {label}"


def is_impedance(value: Any) -> bool:
    """Whether Python and JSON disagree on the value's type (a bool, an integral float)."""
    if isinstance(value, bool):
        return True

    if isinstance(value, float):
        return value.is_integer()

    if isinstance(value, list):
        return any(is_impedance(item) for item in value)

    if isinstance(value, dict):
        return any(is_impedance(item) for item in value.values())

    return False


# The battery without the values the type models disagree on. Those never count
# toward narrower or wider, so they are not probed at all.
PROBES = [value for value in BATTERY if not is_impedance(value)]


def schema_accepts(schema: Schema, value: Any) -> bool:
    """Whether the schema accepts the value.

    Anything the schema raises counts as a rejection, not only ``Invalid``: a
    validator that crashes on a value does not accept it either. The value is
    copied because some validators change what they are given.
    """
    try:
        schema(copy.deepcopy(value))
    except Exception:  # noqa: BLE001
        return False

    return True


def classify(
    document: Any, validator_class: Any, verdicts: list[bool]
) -> dict[str, Any]:
    """Classify a rendered document against the schema's verdicts on the probes."""
    checker = validator_class(document)
    narrow: list[Any] = []
    wide: list[Any] = []

    for value, schema_ok in zip(PROBES, verdicts, strict=True):
        try:
            document_ok = checker.is_valid(value)
        except Exception as exc:  # noqa: BLE001
            return {"class": f"doc-error:{type(exc).__name__}"}

        if schema_ok == document_ok:
            continue

        if schema_ok:
            narrow.append(value)
        else:
            wide.append(value)

    if document == {}:
        verdict = "open" if wide else "open=exact"
    elif narrow and wide:
        verdict = "NARROWER+wider"
    elif narrow:
        verdict = "NARROWER"
    elif wide:
        verdict = "wider"
    else:
        verdict = "exact"

    return {"class": verdict, "narrow": narrow}


def strict_result(
    encode: Callable[..., Any], schema: Schema, options: dict[str, str]
) -> str:
    """What the encoder does with ``strict=True``: ``ok``, ``refuses`` or ``raises:X``."""
    try:
        encode(schema, strict=True, **options)
    except SchemaError:
        return "refuses"
    except Exception as exc:  # noqa: BLE001
        return f"raises:{type(exc).__name__}"

    return "ok"


def encoder_cell(encoder: str, schema: Schema, verdicts: list[bool]) -> dict[str, Any]:
    """One encoder's cell for a row: its class and strict result.

    The cell also carries the document and the narrow values, so a failing test
    can show them; neither is written to the expectations file.
    """
    encode, validator_class, options = ENCODERS[encoder]
    strict = strict_result(encode, schema, options)

    try:
        document = encode(schema, **options)
    except Exception as exc:  # noqa: BLE001
        return {"class": f"raises:{type(exc).__name__}", "strict": strict}

    cell = classify(document, validator_class, verdicts)
    cell["strict"] = strict
    cell["document"] = document
    return cell


def field_list_class(schema: Schema) -> str:
    """The field list cell for a row: ``rendered``, ``empty`` or ``raises:X``."""
    try:
        fields = to_field_list(schema)
    except Exception as exc:  # noqa: BLE001
        return f"raises:{type(exc).__name__}"

    return "rendered" if fields else "empty"


def compute_matrix() -> dict[str, dict[str, Any]]:
    """Render and classify every row; keyed by row id."""
    matrix: dict[str, dict[str, Any]] = {}

    # Some rows build deprecated or odd shapes on purpose; their warnings are
    # expected and say nothing about the encoders.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")

        for name, shapes in ROWS.items():
            for label, build in shapes:
                identifier = row_id(name, label)
                try:
                    node = build()
                    schema = node if isinstance(node, Schema) else Schema(node)
                except Exception as exc:
                    msg = f"row {identifier!r} fails to build: {exc!r}"
                    raise RuntimeError(msg) from exc

                verdicts = [schema_accepts(schema, value) for value in PROBES]
                row = {
                    encoder: encoder_cell(encoder, schema, verdicts)
                    for encoder in ENCODERS
                }
                row["field_list"] = field_list_class(schema)
                matrix[identifier] = row

    return matrix


def load_expectations() -> dict[str, dict[str, str | None]]:
    """The checked-in expectations, keyed by row id."""
    return json.loads(EXPECTATIONS_PATH.read_text(encoding="utf-8"))


def expectations_from(
    matrix: dict[str, dict[str, Any]], previous: dict[str, dict[str, str | None]]
) -> dict[str, dict[str, str | None]]:
    """The expectations for a computed matrix, keeping the reasons already named.

    Each row is flat: ``field_list``, and per encoder ``<encoder>`` (the class),
    ``<encoder>_strict``, and ``<encoder>_reason`` on a narrower cell only. Flat
    keeps one fact per line, so a changed cell is a one-line diff.

    A narrower cell keeps its reason only when it was narrower before too. One
    that is new or newly narrower gets ``None``, which the test refuses until a
    person names the reason.
    """
    expectations: dict[str, dict[str, str | None]] = {}

    for identifier, row in matrix.items():
        before = previous.get(identifier, {})
        entry: dict[str, str | None] = {"field_list": row["field_list"]}

        for encoder in ENCODERS:
            verdict = row[encoder]["class"]
            entry[encoder] = verdict
            entry[f"{encoder}_strict"] = row[encoder]["strict"]

            if verdict in NARROWER_CLASSES:
                was_narrower = before.get(encoder) in NARROWER_CLASSES
                reason = before.get(f"{encoder}_reason") if was_narrower else None
                entry[f"{encoder}_reason"] = reason

        expectations[identifier] = entry

    return expectations


def write_expectations(expectations: dict[str, dict[str, str | None]]) -> None:
    """Write the expectations file, keys sorted, in the form prettier keeps."""
    text = json.dumps(expectations, indent=2, sort_keys=True, ensure_ascii=False)
    EXPECTATIONS_PATH.write_text(text + "\n", encoding="utf-8")


def main(arguments: list[str]) -> int:
    """Regenerate the expectations file (``--update``)."""
    if arguments != ["--update"]:
        print("usage: python -m tests.codecs.codec_matrix --update")  # noqa: T201
        return 2

    previous = load_expectations() if EXPECTATIONS_PATH.exists() else {}
    expectations = expectations_from(compute_matrix(), previous)
    write_expectations(expectations)
    print(f"Wrote {len(expectations)} rows to {EXPECTATIONS_PATH.name}.")  # noqa: T201

    for identifier, entry in expectations.items():
        for key, value in entry.items():
            if key.endswith("_reason") and value is None:
                print(f"Name the reason for: {identifier} [{key}]")  # noqa: T201

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
