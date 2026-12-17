"""CodSpeed benchmarks for probatio's validation hot paths.

Run with: ``uv run --no-sync pytest bench --codspeed``. These are tracked per-PR
by CodSpeed so a performance regression shows up in review. They are not part of
the normal test run (testpaths is ``tests``).

Every benchmark pins its compile policy explicitly; none rides the process default.
That matters because the default is ``AUTO``, which compiles a schema once it has
been validated enough times, and a benchmark loops far past that threshold. Left to
the default, the interpreted benchmarks would silently start measuring generated
code mid-run, so the numbers would mix two engines and break the CodSpeed history.
Instead:

- The interpreted benchmarks build their schema with ``compile=False``. They are the
  engine baseline, continuous with every prior CodSpeed run.
- The ``*_compiled`` benchmarks call ``.compile()`` eagerly, so the generated
  validator is in place before the first measured call, with no warmup to mix in.
  A guard test asserts each one really swapped in generated code, so a future
  generator change cannot quietly turn a compiled benchmark back into an interpreted
  one without anyone noticing.
- ``test_generate_*`` measures the code generation itself (the cost being monitored),
  not validation.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import probatio
from probatio._codegen import _is_plain_dict_subclass, compile_mapping


def _is_compiled(schema: probatio.Schema) -> bool:
    """Report whether the schema swapped in a generated validator."""
    return getattr(schema._compiled, "__name__", "") == "_validate"


def _config_schema() -> dict[Any, Any]:
    """The declarative config schema, fresh each call (for the compile benchmark)."""
    return {
        probatio.Required("name"): str,
        probatio.Optional("port", default=8080): probatio.All(
            probatio.Coerce(int),
            probatio.Range(min=1, max=65535),
        ),
        probatio.Optional("host", default="localhost"): str,
        probatio.Optional("tags", default=list): [str],
        probatio.Optional("mode"): probatio.In(["auto", "manual", "off"]),
    }


CONFIG = probatio.Schema(_config_schema(), compile=False)
CONFIG_COMPILED = probatio.Schema(_config_schema()).compile()
CONFIG_PAYLOAD = {
    "name": "service",
    "port": "443",
    "host": "example.com",
    "tags": ["a", "b", "c"],
    "mode": "auto",
}


def test_validate_config(benchmark: Any) -> None:
    """Validate a configuration-style payload (interpreted)."""
    result = benchmark(CONFIG, CONFIG_PAYLOAD)
    # Assert the work actually happened (port coerced to int), so a benchmark
    # cannot look faster by quietly skipping validation.
    assert result["port"] == 443


def test_validate_config_compiled(benchmark: Any) -> None:
    """Validate the same config payload through the generated validator."""
    result = benchmark(CONFIG_COMPILED, CONFIG_PAYLOAD)
    assert result["port"] == 443


# The same schema with only the required key given, so every defaulted key is
# absent. The payload above supplies them all, which leaves filling a default (the
# marker's ``default`` is read on each validation) and running a factory unmeasured.
CONFIG_DEFAULTS_PAYLOAD = {"name": "service"}
CONFIG_DEFAULTS_RESULT = {
    "name": "service",
    "port": 8080,
    "host": "localhost",
    "tags": [],
}


def test_validate_config_defaults(benchmark: Any) -> None:
    """Validate a payload that leaves every defaulted key absent (interpreted)."""
    result = benchmark(CONFIG, CONFIG_DEFAULTS_PAYLOAD)
    # Assert every default was filled, so the benchmark cannot look faster by
    # skipping one.
    assert result == CONFIG_DEFAULTS_RESULT


def test_validate_config_defaults_compiled(benchmark: Any) -> None:
    """Fill the same defaults through the generated validator."""
    result = benchmark(CONFIG_COMPILED, CONFIG_DEFAULTS_PAYLOAD)
    assert result == CONFIG_DEFAULTS_RESULT


def test_compile_config(benchmark: Any) -> None:
    """Build the full configuration schema from scratch (no code generation)."""
    result = benchmark(lambda: probatio.Schema(_config_schema(), compile=False))
    assert isinstance(result, probatio.Schema)


def test_generate_config(benchmark: Any) -> None:
    """Generate a validator for the config mapping: the codegen plus exec cost."""
    validator = probatio.Schema(_config_schema(), compile=False)._compiled
    result = benchmark(compile_mapping, validator)
    # Assert the generator accepted the mapping, so the benchmark cannot look faster
    # by bailing to None on a shape it no longer handles.
    assert result is not None


def _list_schema(**kwargs: Any) -> probatio.Schema:
    """A single-element list schema (coerced, range-checked numbers)."""
    return probatio.Schema(
        [probatio.All(probatio.Coerce(int), probatio.Range(min=0))], **kwargs
    )


LIST = _list_schema(compile=False)
LIST_COMPILED = _list_schema().compile()
LIST_PAYLOAD = [str(value) for value in range(50)]


def test_validate_list(benchmark: Any) -> None:
    """Validate a list of coerced, range-checked numbers (interpreted)."""
    result = benchmark(LIST, LIST_PAYLOAD)
    assert result == list(range(50))


def test_validate_list_compiled(benchmark: Any) -> None:
    """Validate the same list through the generated per-item loop."""
    result = benchmark(LIST_COMPILED, LIST_PAYLOAD)
    assert result == list(range(50))


def test_validate_any_miss(benchmark: Any) -> None:
    """Reject a value against an Any whose branches all fail (the deepest-error path)."""
    schema = probatio.Schema(probatio.Any(int, float, str), compile=False)

    def run() -> bool:
        try:
            schema(None)
        except probatio.MultipleInvalid:
            return True
        return False

    # Assert the value was actually rejected, so the benchmark cannot look faster
    # by quietly accepting it.
    assert benchmark(run) is True


# A miss on an ``In`` with a realistic number of string options: the message lists
# them all, sorted, and the error keeps them for a "did you mean" hint. The hint
# itself is matched only when read, so this measures building the error, not difflib.
IN_MISS = probatio.Schema(
    probatio.In([f"option_{index:02d}" for index in range(50)]), compile=False
)


def test_validate_in_miss(benchmark: Any) -> None:
    """Reject a value that is not one of fifty string options."""

    def run() -> bool:
        try:
            IN_MISS("option_xx")
        except probatio.MultipleInvalid:
            return True
        return False

    # Assert the value was actually rejected, so the benchmark cannot look faster
    # by quietly accepting it.
    assert benchmark(run) is True


class _LightAttr(StrEnum):
    """Service field names as a ``StrEnum``, the way Home Assistant now spells them."""

    BRIGHTNESS = "brightness"
    BRIGHTNESS_PCT = "brightness_pct"
    BRIGHTNESS_STEP = "brightness_step"
    COLOR_TEMP_KELVIN = "color_temp_kelvin"
    RGB_COLOR = "rgb_color"
    TRANSITION = "transition"
    FLASH = "flash"
    EFFECT = "effect"


def _entity_service_schema(**kwargs: Any) -> probatio.Schema:
    """An entity service schema shaped like Home Assistant's ``light.turn_on``.

    Every entity service schema carries ``Remove("metadata")``, its field names are
    ``StrEnum`` members, and the brightness and color fields are each an
    ``Exclusive`` group.
    """
    return probatio.Schema(
        {
            probatio.Optional("entity_id"): [str],
            probatio.Optional("device_id"): [str],
            probatio.Optional("area_id"): [str],
            probatio.Remove("metadata"): dict,
            probatio.Exclusive(_LightAttr.BRIGHTNESS, "brightness"): probatio.All(
                probatio.Coerce(int), probatio.Range(min=0, max=255)
            ),
            probatio.Exclusive(_LightAttr.BRIGHTNESS_PCT, "brightness"): probatio.All(
                probatio.Coerce(float), probatio.Range(min=0, max=100)
            ),
            probatio.Exclusive(_LightAttr.BRIGHTNESS_STEP, "brightness"): probatio.All(
                probatio.Coerce(int), probatio.Range(min=-255, max=255)
            ),
            probatio.Exclusive(_LightAttr.COLOR_TEMP_KELVIN, "color"): probatio.All(
                probatio.Coerce(int), probatio.Range(min=1)
            ),
            probatio.Exclusive(_LightAttr.RGB_COLOR, "color"): [
                probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=255))
            ],
            probatio.Optional(_LightAttr.TRANSITION): probatio.All(
                probatio.Coerce(float), probatio.Range(min=0, max=6553)
            ),
            probatio.Optional(_LightAttr.FLASH): probatio.In(["short", "long"]),
            probatio.Optional(_LightAttr.EFFECT): str,
        },
        **kwargs,
    )


def _entity_service_auto_schema() -> probatio.Schema:
    """The entity service schema, built and warmed under ``AUTO``, as Core runs it."""
    previous = probatio.get_compile_policy()
    probatio.set_compile_policy(probatio.CompilePolicy.AUTO)
    try:
        schema = _entity_service_schema()
        for _ in range(200):  # past the AUTO threshold, so the engine is steady
            schema(ENTITY_SERVICE_PAYLOAD)
    finally:
        probatio.set_compile_policy(previous)
    return schema


ENTITY_SERVICE_PAYLOAD = {
    "entity_id": ["light.kitchen", "light.hallway"],
    "metadata": {"source": "automation"},
    "brightness_pct": 50,
    "color_temp_kelvin": 3000,
    "transition": 2,
}
ENTITY_SERVICE_RESULT = {
    "entity_id": ["light.kitchen", "light.hallway"],
    "brightness_pct": 50.0,
    "color_temp_kelvin": 3000,
    "transition": 2.0,
}
ENTITY_SERVICE = _entity_service_schema(compile=False)
ENTITY_SERVICE_AUTO = _entity_service_auto_schema()


def test_validate_entity_service(benchmark: Any) -> None:
    """Validate a ``light.turn_on`` style service call (interpreted)."""
    result = benchmark(ENTITY_SERVICE, ENTITY_SERVICE_PAYLOAD)
    # Assert the metadata was dropped and the values coerced, so the benchmark
    # cannot look faster by skipping either.
    assert result == ENTITY_SERVICE_RESULT


def test_validate_entity_service_auto(benchmark: Any) -> None:
    """Validate the same service call under ``AUTO``, past the compile threshold."""
    result = benchmark(ENTITY_SERVICE_AUTO, ENTITY_SERVICE_PAYLOAD)
    assert result == ENTITY_SERVICE_RESULT


def test_validate_exclusive_group(benchmark: Any) -> None:
    """Validate a mapping carrying an exclusive group (the group post-pass)."""
    schema = probatio.Schema(
        {
            probatio.Exclusive("a", "g"): int,
            probatio.Exclusive("b", "g"): int,
            probatio.Optional("c"): int,
        },
        compile=False,
    )
    result = benchmark(schema, {"a": 1, "c": 3})
    assert result == {"a": 1, "c": 3}


# A payload that fails the config schema two ways at once: a value that cannot
# coerce (a dictionary-value error with a path) and an unknown key (the extra-key
# "did you mean ...?" suggestion). This drives the error-construction path:
# building the path, aggregating into MultipleInvalid, and the suggestion lookup.
CONFIG_BAD_PAYLOAD = {
    "name": "service",
    "port": "not-a-number",
    "surplus": 1,
}


def test_validate_config_reject(benchmark: Any) -> None:
    """Reject a config payload with a bad value and an unknown key (the error path)."""

    def run() -> int:
        try:
            CONFIG(CONFIG_BAD_PAYLOAD)
        except probatio.MultipleInvalid as err:
            return len(err.errors)
        return 0

    # Assert both failures were reported, so the benchmark cannot look faster by
    # short-circuiting the error collection.
    assert benchmark(run) == 2


def _leaf_heavy_schema() -> dict[Any, Any]:
    """A wide mapping of built-in leaf validators, fresh each call."""
    return {
        probatio.Required("email"): probatio.Email(),
        probatio.Required("ip"): probatio.IPv4Address(),
        probatio.Required("host"): probatio.Hostname(),
        probatio.Required("code"): probatio.Match(r"^[A-Z]{3}$"),
        probatio.Required("slug"): probatio.Slug(),
    }


LEAF_HEAVY = probatio.Schema(_leaf_heavy_schema(), compile=False)
LEAF_HEAVY_COMPILED = probatio.Schema(_leaf_heavy_schema()).compile()
LEAF_HEAVY_PAYLOAD = {
    "email": "user@example.com",
    "ip": "192.168.1.1",
    "host": "example.com",
    "code": "ABC",
    "slug": "my-slug",
}


def test_validate_leaf_heavy(benchmark: Any) -> None:
    """Validate a mapping of built-in leaf validators (Email, IP, Match, ...)."""
    result = benchmark(LEAF_HEAVY, LEAF_HEAVY_PAYLOAD)
    assert result["email"] == "user@example.com"


def test_validate_leaf_heavy_compiled(benchmark: Any) -> None:
    """Validate the leaf-heavy mapping through the generated validator."""
    result = benchmark(LEAF_HEAVY_COMPILED, LEAF_HEAVY_PAYLOAD)
    assert result["email"] == "user@example.com"


def _nested_schema() -> dict[Any, Any]:
    """A nested mapping (sub-mapping and a list), fresh each call."""
    return {
        probatio.Required("entity_id"): str,
        probatio.Optional("data", default=dict): {
            probatio.Optional("brightness"): probatio.All(
                probatio.Coerce(int),
                probatio.Range(min=0, max=255),
            ),
            probatio.Optional("rgb"): [
                probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=255)),
            ],
        },
    }


NESTED = probatio.Schema(_nested_schema(), compile=False)
NESTED_COMPILED = probatio.Schema(_nested_schema()).compile()
NESTED_PAYLOAD = {
    "entity_id": "light.kitchen",
    "data": {"brightness": "200", "rgb": [255, 0, 0]},
}


def test_validate_nested(benchmark: Any) -> None:
    """Validate a nested mapping (recursing into a sub-mapping and a list)."""
    result = benchmark(NESTED, NESTED_PAYLOAD)
    assert result["data"]["brightness"] == 200


def test_validate_nested_compiled(benchmark: Any) -> None:
    """Validate the nested mapping through the generated top-level validator."""
    result = benchmark(NESTED_COMPILED, NESTED_PAYLOAD)
    assert result["data"]["brightness"] == 200


class _YamlMapping(dict[Any, Any]):
    """A dict subclass that overrides nothing, the way a YAML loader hands one out."""


# The nested payload as a YAML loader returns it: every mapping, the nested one
# included, is a plain dict subclass. The generated code serves those too, and the
# result keeps the subclass, so this tracks that path against the plain-dict one.
NESTED_YAML_PAYLOAD = _YamlMapping(
    entity_id="light.kitchen",
    data=_YamlMapping(brightness="200", rgb=[255, 0, 0]),
)


def test_validate_nested_dict_subclass_compiled(benchmark: Any) -> None:
    """Validate the nested mapping, given as dict subclasses, through generated code."""
    result = benchmark(NESTED_COMPILED, NESTED_YAML_PAYLOAD)
    assert type(result["data"]) is _YamlMapping
    assert result["data"]["brightness"] == 200


# A composed schema: a pre-built Schema instance reused as a mapping value, the
# way large applications (Home Assistant among them) assemble config schemas from
# shared pieces. The nested Schema goes through the callable-wrapping path rather
# than compiling inline like a plain dict value does, so this tracks the cost of
# composition itself.
_COMPOSED_DATA = probatio.Schema(
    {
        probatio.Optional("brightness"): probatio.All(
            probatio.Coerce(int),
            probatio.Range(min=0, max=255),
        ),
    },
    compile=False,
)
COMPOSED = probatio.Schema(
    {
        probatio.Required("entity_id"): str,
        probatio.Optional("data", default=dict): _COMPOSED_DATA,
    },
    compile=False,
)
COMPOSED_PAYLOAD = {"entity_id": "light.kitchen", "data": {"brightness": "200"}}


def test_validate_composed(benchmark: Any) -> None:
    """Validate a mapping whose value is a nested, pre-built Schema instance."""
    result = benchmark(COMPOSED, COMPOSED_PAYLOAD)
    assert result["data"]["brightness"] == 200


def _combinator_auto_schema() -> probatio.Schema:
    """A combinator with a mapping branch, built and warmed under ``AUTO``.

    Under the default ``AUTO`` policy the mapping branch arms for lazy
    compilation, and the combinator captures the armed bootstrap at construction.
    Warming past the compile threshold resolves the schema onto the generated
    validator, but the combinator keeps calling through its captured (now stale)
    reference; that steady-state delegation is exactly what real applications run
    with, and what this benchmark tracks.
    """
    previous = probatio.get_compile_policy()
    probatio.set_compile_policy(probatio.CompilePolicy.AUTO)
    try:
        schema = probatio.Schema(
            probatio.Any({probatio.Required("value"): int}, str),
        )
        for _ in range(200):  # past the AUTO threshold, so the engine is steady
            schema(COMBINATOR_AUTO_PAYLOAD)
    finally:
        probatio.set_compile_policy(previous)
    return schema


COMBINATOR_AUTO_PAYLOAD = {"value": 1}
COMBINATOR_AUTO = _combinator_auto_schema()


def test_validate_combinator_auto(benchmark: Any) -> None:
    """Validate through a combinator's mapping branch under the AUTO policy."""
    result = benchmark(COMBINATOR_AUTO, COMBINATOR_AUTO_PAYLOAD)
    assert result == {"value": 1}


@probatio.probatio
def _decorated_scale(value: int, factor: int = 1, *, label: str = "x") -> int:
    """A decorated function with typed annotations (the argument hot path)."""
    del label
    return value * factor


@probatio.probatio
def _decorated_forward(a, b, c=None):  # type: ignore[no-untyped-def]
    """A decorated function with no annotations: nothing validates, only binding."""
    return (a, b, c)


def test_validate_decorated_call(benchmark: Any) -> None:
    """Call a decorated function with typed, validated arguments."""
    result = benchmark(_decorated_scale, 21, factor=2, label="y")
    assert result == 42


def test_validate_decorated_passthrough(benchmark: Any) -> None:
    """Call a decorated function with nothing to validate (pure binding cost)."""
    result = benchmark(_decorated_forward, 1, b=2)
    assert result == (1, 2, None)


def test_combinator_auto_measures_the_stale_bootstrap() -> None:
    """Guard: the AUTO benchmark really runs the captured-bootstrap delegation.

    The branch must still be the bound bootstrap (the capture is permanent) and
    its schema must have resolved onto the generated validator, so the benchmark
    measures steady-state delegation, not warmup or the interpreted engine.
    """
    branch = COMBINATOR_AUTO.schema._compiled[0]
    assert getattr(branch, "__func__", None) is probatio.Schema._bootstrap
    assert _is_compiled(branch.__self__)


@dataclass
class _Service:
    """A small dataclass, the clearest compiled win (validate and construct fused)."""

    name: str
    port: int
    enabled: bool
    weight: float


SERVICE = probatio.DataclassSchema(_Service, compile=False)
SERVICE_COMPILED = probatio.DataclassSchema(_Service).compile()
SERVICE_PAYLOAD = {"name": "service", "port": 443, "enabled": True, "weight": 1.5}


def test_validate_dataclass(benchmark: Any) -> None:
    """Validate and construct a dataclass (interpreted)."""
    result = benchmark(SERVICE, SERVICE_PAYLOAD)
    assert result.port == 443


def test_validate_dataclass_compiled(benchmark: Any) -> None:
    """Validate and construct a dataclass through the fused generated validator."""
    result = benchmark(SERVICE_COMPILED, SERVICE_PAYLOAD)
    assert result.port == 443


@dataclass
class _Reading:
    """A unit/value pair, the nested leaf of a dataclass tree."""

    unit: str
    value: float


@dataclass
class _Device:
    """A dataclass holding nested dataclasses: the shape an API response has.

    Compiling the outer dataclass compiles the nested schemas with it, so this is
    where a regression in that recursion shows up; the flat ``_Service`` above
    cannot see one.
    """

    name: str
    power: _Reading
    voltage: _Reading
    current: _Reading | None = None


DEVICE = probatio.DataclassSchema(_Device, compile=False)
DEVICE_COMPILED = probatio.DataclassSchema(_Device).compile()
DEVICE_PAYLOAD = {
    "name": "inverter",
    "power": {"unit": "W", "value": 300.0},
    "voltage": {"unit": "V", "value": 230.1},
    "current": {"unit": "A", "value": 1.3},
}


def test_validate_dataclass_tree(benchmark: Any) -> None:
    """Validate and construct a dataclass with nested dataclasses (interpreted)."""
    result = benchmark(DEVICE, DEVICE_PAYLOAD)
    assert result.power.value == 300.0


def test_validate_dataclass_tree_compiled(benchmark: Any) -> None:
    """Validate and construct a dataclass tree, every level through generated code."""
    result = benchmark(DEVICE_COMPILED, DEVICE_PAYLOAD)
    assert result.power.value == 300.0


def test_compiled_benchmarks_use_the_generated_validator() -> None:
    """Guard: every ``*_compiled`` benchmark really measures generated code."""
    assert _is_compiled(CONFIG_COMPILED)
    assert _is_compiled(LEAF_HEAVY_COMPILED)
    assert _is_compiled(NESTED_COMPILED)
    assert _is_compiled(SERVICE_COMPILED)
    assert _is_compiled(DEVICE_COMPILED)
    assert _is_compiled(LIST_COMPILED)
    assert _is_compiled(ENTITY_SERVICE_AUTO)
    # The subclass benchmark only measures generated code if its payload type
    # qualifies; one that does not would quietly measure the engine instead.
    assert _is_plain_dict_subclass(_YamlMapping)


def _combinator_schema() -> dict[Any, Any]:
    """A combinator-heavy mapping (All/Any/Union nesting), fresh each call."""
    return {
        probatio.Required("mode"): probatio.Any("auto", "manual", "off"),
        probatio.Required("level"): probatio.All(
            probatio.Coerce(int), probatio.Range(min=0, max=10)
        ),
        probatio.Optional("value"): probatio.Any(
            probatio.All(str, probatio.Length(min=1)),
            probatio.All(probatio.Coerce(int), probatio.Range(min=0)),
            None,
        ),
        probatio.Optional("kind"): probatio.Union(int, str, float),
    }


def _deep_schema(depth: int) -> dict[Any, Any]:
    """A mapping nested ``depth`` levels deep, fresh each call.

    Construction cost grows with depth and tree size, so a deep schema is where
    the compile walk actually shows up; a flat schema barely exercises it.
    """
    node: dict[Any, Any] = {probatio.Required("leaf"): int}
    for _ in range(depth):
        node = {probatio.Required("value"): int, probatio.Optional("child"): node}
    return node


def test_compile_nested(benchmark: Any) -> None:
    """Build a nested schema from scratch (recursive compile over a sub-mapping)."""
    result = benchmark(lambda: probatio.Schema(_nested_schema(), compile=False))
    assert isinstance(result, probatio.Schema)


def test_compile_leaf_heavy(benchmark: Any) -> None:
    """Build a wide, many-key mapping from scratch."""
    result = benchmark(lambda: probatio.Schema(_leaf_heavy_schema(), compile=False))
    assert isinstance(result, probatio.Schema)


def test_compile_combinators(benchmark: Any) -> None:
    """Build a combinator-heavy schema (All/Any/Union nesting) from scratch."""
    result = benchmark(lambda: probatio.Schema(_combinator_schema(), compile=False))
    assert isinstance(result, probatio.Schema)


def test_compile_deep(benchmark: Any) -> None:
    """Build a deeply nested schema, where construction cost actually lives."""
    result = benchmark(lambda: probatio.Schema(_deep_schema(16), compile=False))
    assert isinstance(result, probatio.Schema)


def test_validate_nested_compiled_reject(benchmark: Any) -> None:
    """Reject a nested payload through generated code (the bail to the engine)."""
    payload = {"entity_id": "light.kitchen", "data": {"brightness": "dim"}}

    def run() -> bool:
        try:
            NESTED_COMPILED(payload)
        except probatio.MultipleInvalid:
            return True
        return False

    # Assert the value was rejected, so the benchmark cannot look faster by
    # quietly accepting it.
    assert benchmark(run) is True


ANY_FLOAT = probatio.Schema(probatio.Any(None, str, float), compile=False)


def test_validate_any_float_hit(benchmark: Any) -> None:
    """Accept a number through an ``Any`` with a float branch (the float tower)."""
    result = benchmark(ANY_FLOAT, 21)
    # The int is taken by the float branch, which converts it.
    assert result == 21.0
    assert isinstance(result, float)


def _any_mapping_auto_schema() -> probatio.Schema:
    """An ``Any`` over mapping branches, built and warmed under ``AUTO``."""
    previous = probatio.get_compile_policy()
    probatio.set_compile_policy(probatio.CompilePolicy.AUTO)
    try:
        schema = probatio.Schema(
            probatio.Any(
                {probatio.Required("light"): str},
                {probatio.Required("switch"): str},
                {probatio.Required("sensor"): str},
            )
        )
        for _ in range(200):  # past the AUTO threshold, so the engine is steady
            schema(ANY_MAPPING_PAYLOAD)
    finally:
        probatio.set_compile_policy(previous)
    return schema


ANY_MAPPING_PAYLOAD = {"sensor": "temperature"}
ANY_MAPPING_AUTO = _any_mapping_auto_schema()


def test_any_mapping_auto_measures_compiled_branches() -> None:
    """Guard: the fall-through benchmark runs warmed, generated branches."""
    for branch in ANY_MAPPING_AUTO.schema._compiled:
        assert getattr(branch, "__func__", None) is probatio.Schema._bootstrap
        assert _is_compiled(branch.__self__)


def test_validate_any_mapping_fallthrough_auto(benchmark: Any) -> None:
    """Fall through two mapping branches to the third, under ``AUTO``."""
    result = benchmark(ANY_MAPPING_AUTO, ANY_MAPPING_PAYLOAD)
    assert result == ANY_MAPPING_PAYLOAD


MANY_FIELDS = probatio.Schema(
    {probatio.Required(f"field_{index:02d}"): int for index in range(20)},
    compile=False,
)
MANY_FIELDS_BAD = {f"field_{index:02d}": "x" for index in range(20)}


def test_validate_many_errors_as_dict(benchmark: Any) -> None:
    """Reject twenty bad fields and render the errors with ``as_dict()``."""

    def run() -> int:
        try:
            MANY_FIELDS(MANY_FIELDS_BAD)
        except probatio.MultipleInvalid as err:
            return len(err.as_dict()["errors"])
        return 0

    assert benchmark(run) == 20


def test_validate_unknown_keys_with_hints(benchmark: Any) -> None:
    """Reject near-miss unknown keys and render their "did you mean" hints."""
    payload = {f"fieldx_{index:02d}": 1 for index in range(5)}

    def run() -> str:
        try:
            MANY_FIELDS(payload)
        except probatio.MultipleInvalid as err:
            return str(err)
        return ""

    # Rendering the message matches the hints, which is the cost measured.
    assert "did you mean" in benchmark(run)


EXTEND_BASE = probatio.Schema(_nested_schema(), compile=False)
EXTEND_WITH = {
    probatio.Optional("data", default=dict): {probatio.Optional("transition"): int},
    probatio.Optional("timeout", default=10): int,
}


def test_extend(benchmark: Any) -> None:
    """Extend the nested schema: a new key, and one merged into a sub-mapping."""
    result = benchmark(EXTEND_BASE.extend, EXTEND_WITH)
    # The sub-mapping kept its own keys beside the new one.
    assert len(result.schema["data"]) == 3


def test_encode_json_schema(benchmark: Any) -> None:
    """Encode the config schema as a JSON Schema document."""
    result = benchmark(probatio.to_json_schema, CONFIG)
    assert result["type"] == "object"


def test_encode_openapi(benchmark: Any) -> None:
    """Encode the config schema as an OpenAPI schema object."""
    result = benchmark(probatio.to_openapi, CONFIG)
    assert result["type"] == "object"


CONFIG_DOCUMENT = probatio.to_json_schema(CONFIG)


def test_decode_json_schema(benchmark: Any) -> None:
    """Decode a JSON Schema document back into a schema."""
    result = benchmark(probatio.from_json_schema, CONFIG_DOCUMENT)
    assert isinstance(result, probatio.Schema)
