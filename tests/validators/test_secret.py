"""Tests for the Secret key marker and its error redaction."""

from __future__ import annotations

import pickle
import traceback
from collections import deque, namedtuple
from collections.abc import Iterable, Mapping, MappingView
from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

import pytest
import typing_extensions

from probatio import (
    ALLOW_EXTRA,
    PREVENT_EXTRA,
    Alias,
    All,
    AtLeastOne,
    Coerce,
    DataclassSchema,
    ExactSequence,
    Forbidden,
    In,
    Invalid,
    Key,
    Length,
    Msg,
    MultipleInvalid,
    Object,
    Optional,
    Remove,
    Required,
    RequiredFieldInvalid,
    Schema,
    SchemaError,
    Secret,
    SomeOf,
    Unique,
    Unordered,
)
from probatio._compile import secret_keys
from probatio._messages import _MAX_REBUILT_DEPTH
from probatio.codecs.jsonschema import from_json_schema
from probatio.error import leaf_errors
from probatio.humanize import humanize_error

if TYPE_CHECKING:
    from collections.abc import Iterator

# The value under a secret key that no surface of its error may show.
LEAKED = "s3cr3t"


def _surfaces(error: Invalid) -> Iterator[str]:
    """Yield every rendering of an error that could quote the offending value."""
    yield str(error)
    yield repr(error)
    yield error.msg
    yield error.error_message
    yield repr(error.args)
    yield repr(error.as_dict())
    yield repr(error.placeholders)
    yield repr(error.context)
    yield repr(error.translation_key)
    yield repr(pickle.loads(pickle.dumps(error)))  # noqa: S301
    yield repr(error.__cause__)
    yield repr(error.__context__)
    yield repr(getattr(error, "__notes__", None))


def _single_error(schema: Schema, data: Any) -> Invalid:
    """Validate data that must fail once, and return that error."""
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    assert len(caught.value.errors) == 1
    return caught.value.errors[0]


def test_secret_passes_the_value_through_unchanged() -> None:
    """A Secret key does not transform its value; it validates and returns as-is."""
    schema = Schema({Required(Secret("password")): str})
    assert schema({"password": "hunter2"}) == {"password": "hunter2"}


def test_secret_redacts_a_failed_value() -> None:
    """A value under a Secret key is redacted from the humanized error."""
    schema = Schema({Required(Secret("password")): int})
    data = {"password": "hunter2-secret"}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    error = caught.value.errors[0]
    assert error.secret is True
    message = humanize_error(data, error)
    assert "hunter2-secret" not in message
    assert "<redacted>" in message


def test_secret_only_redacts_its_own_key() -> None:
    """A non-secret sibling's value is still shown; redaction is targeted."""
    schema = Schema({Required(Secret("password")): int, Required("user"): str})
    data = {"password": "s3cr3t", "user": 123}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    message = humanize_error(data, caught.value)
    assert "s3cr3t" not in message
    assert "Got 123" in message


def test_secret_redacts_a_nested_value() -> None:
    """A failure deep inside a Secret key's value is redacted, not just the leaf."""
    schema = Schema({Secret("creds"): {"token": int}})
    data = {"creds": {"token": "leak-me"}}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    message = humanize_error(data, caught.value)
    assert "leak-me" not in message
    assert "<redacted>" in message


def test_secret_composes_with_optional_either_way() -> None:
    """Optional(Secret(key)) and Secret(Optional(key)) are the same optional secret."""
    outer = Schema({Optional(Secret("password"), default="x"): str})
    inner = Schema({Secret(Optional("password", default="x")): str})
    assert outer({}) == {"password": "x"}
    assert inner({}) == {"password": "x"}


def test_secret_is_optional_when_wrapping_optional() -> None:
    """An absent Optional(Secret(key)) is not a required-key failure."""
    schema = Schema({Optional(Secret("password")): str})
    assert schema({}) == {}


@pytest.mark.eager_interpreted(
    reason="a lazy schema reports a definition error on first use"
)
def test_secret_around_a_type_key_is_rejected() -> None:
    """Secret must name a concrete key, not a type or callable key schema."""
    with pytest.raises(SchemaError):
        Schema({Secret(str): int})


def test_secret_custom_message_is_kept() -> None:
    """A message carried on the Secret marker still surfaces for a missing key."""
    schema = Schema({Required(Secret("password"), msg="password is required"): int})
    with pytest.raises(MultipleInvalid) as caught:
        schema({})
    assert caught.value.errors[0].error_message == "password is required"


def test_secret_survives_compiled_schema() -> None:
    """The compiled path bails to the interpreter on failure, which still redacts."""
    schema = Schema({Required(Secret("password")): int}, compile=True)
    data = {"password": "leak"}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    assert "leak" not in humanize_error(data, caught.value)


def test_secret_redacts_a_message_that_quotes_the_value() -> None:
    """Unique's duplicate list never reaches any surface of a secret's error."""
    schema = Schema({Secret("pw"): Unique()})
    data = {"pw": [LEAKED, LEAKED]}
    error = _single_error(schema, data)

    for surface in _surfaces(error):
        assert LEAKED not in surface
    assert LEAKED not in humanize_error(data, error)
    assert humanize_error(data, error) == "not a valid value at 'pw'. Got <redacted>"
    assert error.translation_key == "not_a_valid_value"
    assert error.placeholders == {}
    assert error.code == "value"
    assert error.path == ["pw"]
    assert error.secret is True


def test_secret_drops_a_did_you_mean_hint() -> None:
    """An In near-miss under a secret gives no hint one typo from the value."""
    schema = Schema({Secret("pw"): In(["hunter2", "letmein"])})
    error = _single_error(schema, {"pw": "hunter3"})

    for surface in _surfaces(error):
        assert "hunter" not in surface
    assert error.context == {}
    assert error.code == "not_in_list"


def test_secret_drops_a_chained_cause() -> None:
    """Coerce's chained ValueError, which quotes the value, is dropped."""
    schema = Schema({Secret("pw"): Coerce(int)})
    error = _single_error(schema, {"pw": LEAKED})

    assert error.__cause__ is None
    assert error.__context__ is None
    assert error.__suppress_context__ is True
    for surface in _surfaces(error):
        assert LEAKED not in surface
    assert error.code == "coerce"


def test_secret_redacts_errors_deep_in_its_value() -> None:
    """Errors nested in a secret key's mapping or list are redacted as well."""
    schema = Schema({Secret("creds"): {"pw": Unique(), "pins": [In(["1234"])]}})
    data = {"creds": {"pw": [LEAKED, LEAKED], "pins": ["1235"]}}
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert len(caught.value.errors) == 2
    for error in caught.value.errors:
        assert error.secret is True
        assert error.msg == "not a valid value"
        for surface in _surfaces(error):
            assert LEAKED not in surface
            assert "1235" not in surface
            assert "1234" not in surface
    paths = sorted(error.path for error in caught.value.errors)
    assert paths == [["creds", "pins", 0], ["creds", "pw"]]


def test_secret_redacts_a_collection_a_validator_nests() -> None:
    """A MultipleInvalid a custom validator raises inside a secret is redacted."""

    def reject(value: Any) -> Any:
        """Raise a hand-nested collection that quotes the value."""
        raise MultipleInvalid([MultipleInvalid([Invalid(f"bad {value}")])])

    schema = Schema({Secret("pw"): reject})
    with pytest.raises(MultipleInvalid) as caught:
        schema({"pw": LEAKED})

    assert LEAKED not in repr(caught.value)
    assert caught.value.secret is True


def _passwords_match(value: dict[str, Any]) -> dict[str, Any]:
    """Reject a mapping whose password and confirmation differ."""
    if value["password"] != value["confirm"]:
        msg = "passwords do not match"
        raise Invalid(msg)
    return value


_ACCOUNT = {Secret("password"): str, "confirm": str}


@dataclass
class _Login:
    """A dataclass with a secret field, used as a type argument."""

    password: Annotated[str, Key(secret=True)]


@dataclass(frozen=True)
class _FrozenLogin:
    """A hashable dataclass with a secret field, used as a set member."""

    password: Annotated[str, Key(secret=True)]


_Pair = namedtuple("_Pair", "password confirm")  # noqa: PYI024 - the untyped kind


class _Plain:
    """An ordinary instance that holds a password by attribute."""

    def __init__(self, password: str) -> None:
        self.password = password

    def __repr__(self) -> str:
        return f"_Plain({self.password!r})"


class _Slotted:
    """A slotted instance that holds a password by attribute."""

    __slots__ = ("password",)

    def __init__(self, password: str) -> None:
        self.password = password

    def __repr__(self) -> str:
        return f"_Slotted({self.password!r})"


class _Refusing:
    """An instance whose password attribute raises when it is read."""

    @property
    def password(self) -> str:
        message = "no reading"
        raise RuntimeError(message)


class _LoginDict(TypedDict):
    """A TypedDict with a secret field that also goes by an alias."""

    password: Annotated[str, Key(secret=True, alias="pw")]


class _Stream(typing_extensions.TypedDict, extra_items=Iterable[int]):
    """A TypedDict that only translates under a policy that overrides its own."""

    password: Annotated[str, Key(secret=True)]


class _Open(typing_extensions.TypedDict, extra_items=_LoginDict):
    """A TypedDict whose extra items hold a secret, unless a policy overrides them."""

    name: str


@dataclass
class _Team:
    """A dataclass with no secret field of its own that holds one that has."""

    logins: list[Any]


@dataclass
class _Branch:
    """A dataclass with a secret field that holds more of itself."""

    token: Annotated[str, Key(secret=True)]
    branches: list[_Branch]


def _humanized(schema: Schema, data: Any) -> str:
    """Validate data that must fail, and return the humanized error."""
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)
    return humanize_error(data, caught.value)


@pytest.mark.parametrize(
    ("schema", "data", "expected"),
    [
        pytest.param(
            All(_ACCOUNT, _passwords_match),
            {"password": LEAKED, "confirm": "x"},
            "passwords do not match. Got {'password': <redacted>, 'confirm': 'x'}",
            id="cross-field check",
        ),
        pytest.param(
            {"account": All({Secret("password"): str}, Length(min=2))},
            {"account": {"password": LEAKED}},
            "length of value must be at least 2 at 'account'. "
            "Got {'password': <redacted>}",
            id="parent key",
        ),
        pytest.param(
            [All(_ACCOUNT, _passwords_match)],
            [{"password": LEAKED, "confirm": "x"}],
            "passwords do not match at '[0]'. "
            "Got {'password': <redacted>, 'confirm': 'x'}",
            id="list of mappings",
        ),
        pytest.param(
            All({"inner": [{Secret("password"): str}]}, Length(min=2)),
            {"inner": [{"password": LEAKED}]},
            "length of value must be at least 2. "
            "Got {'inner': [{'password': <redacted>}]}",
            id="nested deeper",
        ),
        pytest.param(
            All({Alias(Secret("password"), "passwd"): str}, Length(min=2)),
            {"passwd": LEAKED},
            "length of value must be at least 2. Got {'passwd': <redacted>}",
            id="under an alias",
        ),
        pytest.param(
            All({Secret(Alias("password", "passwd")): str}, Length(min=2)),
            {"passwd": LEAKED},
            "length of value must be at least 2. Got {'passwd': <redacted>}",
            id="under an alias, markers the other way round",
        ),
        pytest.param(
            All([Remove({Secret("password"): str})], Length(min=1)),
            [{"password": LEAKED}],
            "length of value must be at least 1. Got [{'password': <redacted>}]",
            id="in a removed sequence element",
        ),
        pytest.param(
            All(
                list[Annotated[dict, Schema({Secret("password"): str})]], Length(min=2)
            ),
            [{"password": LEAKED}],
            "length of value must be at least 2. Got [{'password': <redacted>}]",
            id="in the arguments of a parameterized container",
        ),
        pytest.param(
            All(
                dict[str, list[Annotated[dict, Schema({Secret("password"): str})]]],
                Length(min=2),
            ),
            {"accounts": [{"password": LEAKED}]},
            "length of value must be at least 2. "
            "Got {'accounts': [{'password': <redacted>}]}",
            id="in a parameterized container inside another",
        ),
        pytest.param(
            All(list[_Login], Length(min=2)),
            [{"password": LEAKED}],
            "length of value must be at least 2. Got [{'password': <redacted>}]",
            id="in a dataclass among the type arguments",
        ),
        pytest.param(
            All(Annotated[dict, Schema({Secret("password"): str})], Length(min=2)),
            {"password": LEAKED},
            "length of value must be at least 2. Got {'password': <redacted>}",
            id="in an annotation that is no container",
        ),
        pytest.param(
            All(dict[str, list[_LoginDict]], Length(min=2)),
            {"logins": [{"pw": LEAKED}]},
            "length of value must be at least 2. Got {'logins': [{'pw': <redacted>}]}",
            id="in a TypedDict among nested type arguments, under its alias",
        ),
        pytest.param(
            All(list[_Branch], Length(min=2)),
            [{"token": LEAKED, "branches": [{"token": LEAKED, "branches": []}]}],
            "length of value must be at least 2. Got [{'token': <redacted>, "
            "'branches': [{'token': <redacted>, 'branches': []}]}]",
            id="in a dataclass that holds itself",
        ),
        pytest.param(
            All({"a": list[_Login], "b": list[_LoginDict]}, Length(min=3)),
            {"a": [{"password": LEAKED}], "b": [{"pw": LEAKED}]},
            "length of value must be at least 3. "
            "Got {'a': [{'password': <redacted>}], 'b': [{'pw': <redacted>}]}",
            id="in two parameterized containers side by side",
        ),
        pytest.param(
            All(list[_Login], Length(min=2)),
            [_Login(LEAKED)],
            "length of value must be at least 2. Got [<redacted>]",
            id="in a dataclass instance that was built already",
        ),
        pytest.param(
            All({Secret("password"): str, "team": object}, Length(min=3)),
            {"password": LEAKED, "team": _Team([_Login(LEAKED)])},
            "length of value must be at least 3. "
            "Got {'password': <redacted>, 'team': <redacted>}",
            id="in a dataclass instance inside another",
        ),
    ],
)
@pytest.mark.parametrize("compile", [False, True])
def test_secret_is_masked_in_a_container_an_error_prints(
    schema: Any,
    data: Any,
    expected: str,
    compile: bool,  # noqa: A002, FBT001 - the Schema keyword it is passed to
) -> None:
    """An error on a container holding a secret key masks that key's value."""
    assert _humanized(Schema(schema, compile=compile), data) == expected


def _raises_a_nested_collection(_value: Any) -> Any:
    """Fail the way a validator that gathers its own errors in groups does."""
    raise MultipleInvalid([MultipleInvalid([Invalid("bad")])])


@pytest.mark.parametrize("compile", [False, True])
def test_secret_is_masked_under_a_collection_inside_a_collection(
    compile: bool,  # noqa: A002, FBT001 - the Schema keyword it is passed to
) -> None:
    """An error nested in a collection inside a collection still masks the secret."""
    schema = Schema(
        All({Secret("password"): str}, _raises_a_nested_collection), compile=compile
    )

    message = _humanized(schema, {"password": LEAKED})

    assert LEAKED not in message
    assert "{'password': <redacted>}" in message


class _CollidingKey:
    """A key that hashes like ``"password"`` and refuses to be compared."""

    def __hash__(self) -> int:
        return hash("password")

    def __eq__(self, other: object) -> bool:
        message = "no comparing"
        raise RuntimeError(message)


def test_secret_masking_redacts_a_mapping_whose_key_refuses_to_compare() -> None:
    """A key whose comparison raises gets its whole mapping redacted, not an error."""
    schema = Schema(All({Secret("password"): str, "extra": object}, Length(min=3)))
    data = {"password": LEAKED, "extra": {_CollidingKey(): 1}}

    message = _humanized(schema, data)

    assert LEAKED not in message
    assert "Got {'password': <redacted>, 'extra': <redacted>}" in message


def _fail(_value: Any) -> Any:
    """Fail on any value, so the error prints the container it was given."""
    msg = "bad"
    raise Invalid(msg)


def test_secret_keys_are_found_under_the_policy_the_schema_compiled_with() -> None:
    """A container that only translates under the schema's own policy is still read."""
    schema = Schema(list[_Stream], extra=ALLOW_EXTRA)

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": 5}])

    assert caught.value.errors[0].secret is True


def test_secret_keys_are_found_under_a_nested_schema_s_own_policy() -> None:
    """A nested schema is read under its own policy, so its secret is masked."""
    inner = Schema(list[_Stream], extra=ALLOW_EXTRA)
    schema = Schema(All(inner, Length(min=2)))

    message = _humanized(schema, [{"password": LEAKED}])

    assert (
        message == "length of value must be at least 2. Got [{'password': <redacted>}]"
    )


def test_secret_key_search_does_not_raise_when_a_translation_fails() -> None:
    """A container that does not translate under the policy given is read raw."""
    assert secret_keys(list[_Stream], PREVENT_EXTRA) == frozenset()


@dataclass
class _Bag(dict[str, Any]):
    """A dataclass that is a mapping as well, with a field that is no secret."""

    label: str = "bag"


def test_dataclass_that_is_a_mapping_is_masked_as_one() -> None:
    """A dataclass instance that is also a mapping has its secret key masked."""
    bag = _Bag()
    bag["password"] = LEAKED
    schema = Schema(All({Secret("password"): str, "bag": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "bag": bag})

    assert "'bag': {'password': <redacted>}" in message


@pytest.mark.parametrize("container", [set, frozenset])
def test_secret_in_a_set_member_redacts_the_set(container: Any) -> None:
    """A set or frozenset holding a dataclass with a secret reads as redacted."""
    schema = Schema(All({Secret("password"): str, "logins": object}, _fail))
    data = {"password": "x", "logins": container([_FrozenLogin(LEAKED)])}

    assert "'logins': <redacted>" in _humanized(schema, data)


def test_set_without_a_secret_prints_as_before() -> None:
    """A set that holds no secret is printed as it was."""
    schema = Schema(All({Secret("password"): str, "tags": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "tags": {1}})

    assert "{'password': <redacted>, 'tags': {1}}" in message


def test_set_past_the_depth_cap_is_redacted() -> None:
    """Past the depth cap a set is redacted, since it may hold a secret."""
    nested: Any = frozenset({1})
    for _ in range(_MAX_REBUILT_DEPTH - 1):
        nested = [nested]
    schema = Schema(All({Secret("password"): str, "deep": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "deep": nested})

    assert LEAKED not in message
    assert "frozenset" not in message


@pytest.mark.parametrize(
    "value",
    [_Pair(LEAKED, "x"), _Plain(LEAKED), _Slotted(LEAKED), _Refusing()],
    ids=["namedtuple", "instance", "slotted instance", "unreadable attribute"],
)
def test_secret_held_by_attribute_redacts_the_object(value: Any) -> None:
    """An object holding a secret under an attribute of that name reads as redacted."""
    schema = Schema(All({Secret("password"): str, "held": object}, _fail))

    message = _humanized(schema, {"password": "x", "held": value})

    assert "'held': <redacted>" in message


def test_secret_is_masked_in_an_object_schema_value() -> None:
    """An Object schema's secret attribute does not reach the printed value."""
    schema = Schema(All(Object({Secret("password"): str, "confirm": str}), _fail))
    data = _Pair(LEAKED, "x")

    assert _humanized(schema, data) == "bad. Got <redacted>"


def test_secret_is_masked_in_an_object_inside_an_object() -> None:
    """An object holding another object with a secret attribute reads as redacted."""
    account = Object({Secret("password"): str})
    schema = Schema(All(Object({"account": account}), _fail))
    data = SimpleNamespace(account=SimpleNamespace(password=LEAKED))

    assert _humanized(schema, data) == "bad. Got <redacted>"


def test_object_holding_a_mapping_with_a_secret_key_is_redacted() -> None:
    """An object holding a mapping with a secret key reads as redacted."""
    schema = Schema(All({Secret("password"): str, "held": object}, _fail))
    data = {"password": "x", "held": SimpleNamespace(login={"password": LEAKED})}

    assert "'held': <redacted>" in _humanized(schema, data)


class _Unhashable(type):
    """A metaclass whose classes refuse to be hashed."""

    __hash__ = None  # type: ignore[assignment]


class _OfUnhashableType(metaclass=_Unhashable):
    """An instance of a class that cannot be looked up in a set."""

    def __repr__(self) -> str:
        return "<odd>"


def test_value_of_an_unhashable_type_is_redacted() -> None:
    """A value whose type refuses to be hashed is redacted, not raised over."""
    schema = Schema(All({Secret("password"): str, "extra": object}, Length(min=3)))
    data = {"password": LEAKED, "extra": _OfUnhashableType()}

    message = _humanized(schema, data)

    assert "{'password': <redacted>, 'extra': <redacted>}" in message


@pytest.mark.parametrize(
    "declaration",
    [Msg(list[_Open], "bad"), [Remove(list[_Open])], ExactSequence([list[_Open]])],
    ids=["Msg", "Remove in a sequence", "ExactSequence"],
)
def test_secret_keys_are_found_under_the_default_policy_a_wrapper_compiles_with(
    declaration: Any,
) -> None:
    """A wrapper compiles its children under the default policy, so that one is read too."""
    assert secret_keys(declaration, ALLOW_EXTRA) >= {"password", "pw"}


def test_search_budget_counts_scalars_and_keeps_them_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scalars run the search budget down, and past it only containers are redacted."""
    monkeypatch.setattr("probatio.humanize._MAX_MASKED_VALUES", 10)
    schema = Schema(All({Secret("password"): str, "wide": object}, _fail))
    data = {"password": LEAKED, "wide": [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6], [7]]}

    message = _humanized(schema, data)

    assert message == (
        "bad. Got {'password': <redacted>, "
        "'wide': [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6], <redacted>]}"
    )


def test_secret_held_by_a_mapping_key_is_masked() -> None:
    """A key that is an object holding a secret is masked like a value would be."""
    schema = Schema(All({Secret("password"): str, "extra": object}, _fail))
    data = {"password": "x", "extra": {_FrozenLogin(LEAKED): 1}}

    message = _humanized(schema, data)

    assert "{'password': <redacted>, 'extra': {<redacted>: 1}}" in message


def test_secret_keys_are_found_in_a_schema_used_as_a_mapping_key() -> None:
    """A key that is a schema of its own is searched for secret keys as well."""
    declaration = {All(Object({Secret("password"): str})): int}

    assert secret_keys(declaration, PREVENT_EXTRA) == frozenset({"password"})


def test_a_chain_of_dataclass_instances_is_read_once_each() -> None:
    """A chain of nested dataclass instances without a secret prints, and fast."""
    chain: Any = 1
    for _ in range(40):
        chain = _Team(chain)
    schema = Schema(All({Secret("password"): str, "chain": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "chain": chain})

    assert LEAKED not in message
    assert "'chain': _Team(logins=_Team(" in message


def test_a_structure_with_more_paths_than_the_search_visits_still_ends() -> None:
    """A value shared so often that reading every path would not end is cut short."""
    shared: Any = [1]
    for _ in range(40):
        shared = [shared, shared]
    schema = Schema(All({Secret("password"): str, "shared": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "shared": shared})

    # The search gives up deep inside, past what the printout is cut to, so
    # what shows is that it came back at all, with the secret masked.
    assert "{'password': <redacted>, 'shared': [[" in message


@pytest.mark.parametrize("shared_first", [True, False])
def test_secret_keys_are_found_under_each_policy_a_shared_annotation_meets(
    shared_first: bool,  # noqa: FBT001 - which of the two the walk meets first
) -> None:
    """An annotation that failed to translate under one policy is read under another."""
    rows = list[_Stream]
    nested = Schema(rows, extra=ALLOW_EXTRA)
    declaration = [nested, rows] if shared_first else [rows, nested]

    assert secret_keys(declaration, PREVENT_EXTRA) == frozenset({"password"})


def test_dataclass_instance_without_a_secret_prints_as_before() -> None:
    """A dataclass instance holding no secret is printed by its own repr."""
    schema = Schema(All({Secret("password"): str, "team": object}, _fail))
    data = {"password": LEAKED, "team": _Team([1])}

    message = _humanized(schema, data)

    assert "{'password': <redacted>, 'team': _Team(logins=[1])}" in message


def test_dataclass_instance_that_cannot_be_read_is_redacted() -> None:
    """A dataclass instance missing a field reads as redacted, not as an error."""
    team = _Team([1])
    del team.logins
    schema = Schema(All({Secret("password"): str, "team": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "team": team})

    assert "'team': <redacted>" in message


def test_dataclass_instance_holding_itself_is_read_once() -> None:
    """A dataclass instance that holds itself does not send the masking in circles."""
    team = _Team([])
    team.logins.append(team)
    schema = Schema(All({Secret("password"): str, "team": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "team": team})

    assert LEAKED not in message
    assert "'team': _Team(logins=[...])" in message


def test_dataclass_instance_past_the_depth_cap_is_redacted() -> None:
    """Past the depth cap a dataclass instance is redacted, since it may hold a secret."""
    nested: Any = _Team([1])
    for _ in range(_MAX_REBUILT_DEPTH - 1):
        nested = [nested]
    schema = Schema(All({Secret("password"): str, "deep": object}, _fail))

    message = _humanized(schema, {"password": LEAKED, "deep": nested})

    assert LEAKED not in message
    assert "_Team" not in message


def _raises_a_collection_that_shares_and_holds_itself(_value: Any) -> Any:
    """Fail with a collection whose errors are shared forty levels deep, and cyclic."""
    shared: Invalid = Invalid("bad")
    for _ in range(40):
        shared = MultipleInvalid([shared, shared])

    assert isinstance(shared, MultipleInvalid)
    shared.errors.append(shared)
    raise shared


@pytest.mark.parametrize("compile", [False, True])
def test_secret_keys_are_stamped_once_on_a_shared_or_cyclic_collection(
    compile: bool,  # noqa: A002, FBT001 - the Schema keyword it is passed to
) -> None:
    """A collection that shares its errors, or holds itself, is stamped and raised."""
    schema = Schema(
        All(
            {Secret("password"): str}, _raises_a_collection_that_shares_and_holds_itself
        ),
        compile=compile,
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": LEAKED})

    assert caught.value._secret_keys == frozenset({"password"})


def test_secret_is_masked_in_a_container_once_generated() -> None:
    """A generated validator masks a secret in a printed container like the interpreter."""
    value_schema = {"account": All(_ACCOUNT, _passwords_match)}
    interpreted = Schema(value_schema, compile=False)
    compiled = Schema(value_schema, compile=True).compile()
    assert getattr(compiled._compiled, "__name__", "") == "_validate"
    data = {"account": {"password": LEAKED, "confirm": "x"}}

    message = _humanized(compiled, data)
    assert message == _humanized(interpreted, data)
    assert LEAKED not in message
    assert "<redacted>" in message


def test_secret_is_masked_in_a_container_of_a_nested_schema() -> None:
    """A Secret inside a nested Schema is masked when the outer error prints it."""
    inner = Schema(_ACCOUNT)
    schema = Schema({"account": All(inner, _passwords_match)})
    data = {"account": {"password": LEAKED, "confirm": "x"}}
    assert LEAKED not in _humanized(schema, data)


def test_secret_masking_survives_a_cycle_in_the_data() -> None:
    """A container holding itself renders a marker, and its secret stays masked."""
    schema = Schema(All({Secret("password"): str, "loop": object}, Length(min=3)))
    data: dict[str, Any] = {"password": LEAKED}
    data["loop"] = data

    message = _humanized(schema, data)
    assert LEAKED not in message
    assert message.endswith("Got {'password': <redacted>, 'loop': ...}")


class _RefusingMapping(Mapping[str, Any]):
    """A mapping that holds a secret but refuses to hand out its items."""

    def __getitem__(self, key: str) -> Any:
        """Return the secret for its one key."""
        if key != "password":
            raise KeyError(key)
        return LEAKED

    def __iter__(self) -> Iterator[str]:
        """Iterate the one key."""
        return iter(["password"])

    def __len__(self) -> int:
        """Hold one key."""
        return 1

    def items(self) -> Any:
        """Refuse, as a caller's mapping may."""
        msg = "no items for you"
        raise RuntimeError(msg)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        pytest.param({"a": 1}, "{'a': 1}", id="mapping without a secret"),
        pytest.param(["a"], "['a']", id="list without a secret"),
        pytest.param(
            ({"password": LEAKED}, 1),
            "({'password': <redacted>}, 1)",
            id="tuple",
        ),
        pytest.param(
            ({"password": LEAKED},),
            "({'password': <redacted>},)",
            id="one-tuple",
        ),
        pytest.param(
            MappingProxyType({"password": LEAKED}),
            "{'password': <redacted>}",
            id="mapping that is not a dict",
        ),
        pytest.param(_RefusingMapping(), "<redacted>", id="mapping refusing items"),
    ],
)
def test_secret_is_masked_in_every_container_shape(extra: Any, expected: str) -> None:
    """Each container shape a printed value holds masks the secret inside it."""
    schema = Schema(All({Secret("password"): str, "extra": object}, Length(min=3)))
    data = {"password": LEAKED, "extra": extra}
    assert _humanized(schema, data) == (
        "length of value must be at least 3. "
        f"Got {{'password': <redacted>, 'extra': {expected}}}"
    )


def test_secret_masking_gives_up_past_the_depth_cap() -> None:
    """A secret nested past the rendering cap is hidden behind the type's name."""
    schema = Schema(All({Secret("password"): str, "extra": object}, Length(min=3)))
    deep: Any = {"password": LEAKED}
    for _ in range(_MAX_REBUILT_DEPTH):
        deep = [deep]
    data = {"password": "x", "extra": deep}

    message = _humanized(schema, data)
    assert LEAKED not in message
    assert "<list>" in message


def test_container_without_secret_keys_prints_as_before() -> None:
    """Without a Secret in the schema, the printed container is unchanged."""
    schema = Schema(All({"password": str, "confirm": str}, _passwords_match))
    data = {"password": "hunter2", "confirm": "x"}
    assert _humanized(schema, data) == (
        "passwords do not match. Got {'password': 'hunter2', 'confirm': 'x'}"
    )


def test_container_without_the_secret_key_prints_as_before() -> None:
    """A printed container that holds none of the schema's secret keys is unchanged."""
    schema = Schema({Secret("password"): str, "tags": All([str], Length(min=2))})
    data = {"password": "fine", "tags": ["a"]}
    assert _humanized(schema, data) == (
        "length of value must be at least 2 at 'tags'. Got ['a']"
    )


def test_secret_missing_required_key_keeps_its_message() -> None:
    """A missing required secret keeps its message, and is still flagged secret."""
    schema = Schema({Required(Secret("pw")): str})
    error = _single_error(schema, {})

    assert error.msg == "required key not provided"
    assert error.secret is True
    assert error.code == "required"
    assert humanize_error({}, error) == (
        "required key not provided at 'pw'. Got <redacted>"
    )


def test_secret_forbidden_key_is_redacted() -> None:
    """A forbidden secret key is present, so its error is redacted like any other."""
    schema = Schema({Secret(Forbidden("pw", msg="do not send the password")): str})
    error = _single_error(schema, {"pw": LEAKED})

    assert error.secret is True
    assert error.code == "forbidden_key"
    assert LEAKED not in humanize_error({"pw": LEAKED}, error)


def test_secret_required_field_error_from_a_value_is_redacted() -> None:
    """A RequiredFieldInvalid raised about a present value is still redacted."""
    data = {"creds": {"password": LEAKED}}
    schema = Schema({Secret("creds"): AtLeastOne("token")})
    error = _single_error(schema, data)

    assert error.secret is True
    assert error.code == "required"
    assert LEAKED not in humanize_error(data, error)


def test_secret_default_failing_with_a_required_error_is_redacted() -> None:
    """A secret default whose validator raises RequiredFieldInvalid is redacted."""

    def reject(value: str) -> str:
        """Reject the value with a required error that quotes it."""
        msg = f"bad {value}"
        raise RequiredFieldInvalid(msg)

    schema = Schema({Optional(Secret("pw"), default=LEAKED): reject})
    error = _single_error(schema, {})

    assert error.secret is True
    for surface in _surfaces(error):
        assert LEAKED not in surface


def test_secret_canonical_dropped_by_an_alias_is_redacted() -> None:
    """A secret sent under a canonical name the alias refuses is not printed."""
    data = {"pw": LEAKED}
    schema = Schema(
        {Alias(Secret("pw"), "password", required=True, accept_canonical=False): str}
    )
    error = _single_error(schema, data)

    assert error.secret is True
    assert error.code == "required"
    assert LEAKED not in humanize_error(data, error)


def test_secret_nested_missing_key_under_a_default_is_redacted() -> None:
    """A missing key inside a secret's default is redacted, not exempted."""
    inner = Schema({Required("token", msg=f"no token for {LEAKED}"): str, "user": str})
    schema = Schema({Optional(Secret("creds"), default={"user": LEAKED}): inner})
    error = _single_error(schema, {})

    assert error.path == ["creds", "token"]
    assert error.secret is True
    for surface in _surfaces(error):
        assert LEAKED not in surface


def test_secret_removed_by_an_earlier_step_is_not_printed() -> None:
    """A secret an earlier All step removed is not printed by humanize_error."""
    data = {"pw": LEAKED}
    schema = Schema(All({Remove("pw"): str}, {Required(Secret("pw")): str}))
    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert LEAKED not in humanize_error(data, caught.value)


def test_secret_marker_msg_does_not_reach_a_value_error() -> None:
    """A marker msg is only for the missing key; a bad value is still redacted."""
    schema = Schema({Required(Secret("pw"), msg="the password is required"): int})
    error = _single_error(schema, {"pw": LEAKED})

    assert error.msg == "not a valid value"
    assert error.secret is True


def test_secret_redaction_matches_once_compiled() -> None:
    """A compiled schema redacts exactly like the interpreted one."""
    value_schema = {Secret("pw"): Unique(), Secret("pin"): Coerce(int), "user": str}
    interpreted = Schema(value_schema, compile=False)
    compiled = Schema(value_schema, compile=True).compile()
    assert getattr(compiled._compiled, "__name__", "") == "_validate"
    data = {"pw": [LEAKED, LEAKED], "pin": LEAKED, "user": 5}

    def outcome(schema: Schema) -> list[Any]:
        """Render every error of a failing validation, cause included."""
        with pytest.raises(MultipleInvalid) as caught:
            schema(data)
        return [
            (error.as_dict(), repr(error), repr(error.__cause__))
            for error in caught.value.errors
        ]

    assert outcome(compiled) == outcome(interpreted)
    assert LEAKED not in repr(outcome(compiled))


def test_key_secret_redacts_a_dataclass_field_message() -> None:
    """Key(secret=True) on a dataclass field scrubs the error like Secret does."""

    @dataclass
    class Login:
        password: Annotated[list[str], Key(secret=True), Unique()]

    error = _single_error(DataclassSchema(Login), {"password": [LEAKED, LEAKED]})

    for surface in _surfaces(error):
        assert LEAKED not in surface
    assert error.secret is True


class _RefusesItsHook:
    """A validator that raises when it is asked for its child schemas."""

    def __getattr__(self, name: str) -> Any:
        if name == "__probatio_child_schemas__":
            msg = "not telling"
            raise RuntimeError(msg)

        raise AttributeError(name)

    def __call__(self, _value: Any) -> Any:
        msg = "bad"
        raise Invalid(msg)


def test_secret_key_walk_survives_a_validator_refusing_its_hook() -> None:
    """A validator raising on the child-schema hook still fails with its own error."""
    schema = Schema(_RefusesItsHook())

    with pytest.raises(MultipleInvalid, match="bad"):
        schema({"password": "hunter2"})


class _RefusesItsClass:
    """A value that raises when it is asked what class it is."""

    def __getattribute__(self, name: str) -> Any:
        if name == "__class__":
            msg = "not telling"
            raise RuntimeError(msg)

        return object.__getattribute__(self, name)


def test_humanize_redacts_a_container_holding_a_value_it_cannot_read() -> None:
    """A value that raises when classified redacts the container around it."""
    schema = Schema(All({Secret("password"): str, "extra": object}, Length(min=3)))
    data = {"password": "hunter2", "extra": _RefusesItsClass()}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. Got <redacted>"
    )


class _RefusesToBeRead(type):
    """A metaclass that raises when its class is asked what class it is."""

    def __getattribute__(cls, name: str) -> Any:
        if name == "__class__":
            msg = "not telling"
            raise RuntimeError(msg)

        return super().__getattribute__(name)


class _Unreadable(metaclass=_RefusesToBeRead):
    """A type the secret-key walk cannot ask for its type arguments."""


def test_secret_key_walk_survives_a_type_refusing_to_be_read() -> None:
    """A type raising when introspected still fails with the validation error."""
    schema = Schema(_Unreadable)

    with pytest.raises(MultipleInvalid, match="expected _Unreadable"):
        schema("wrong type")


def _reject_at(*path: Any) -> Any:
    """Build a validator that fails with an error at ``path``, as a sibling may."""

    def reject(_value: Any) -> Any:
        msg = "must differ from the old one"
        raise Invalid(msg, path=list(path))

    return reject


def test_humanize_redacts_a_value_whose_path_passes_a_secret_key() -> None:
    """An error a sibling validator raises at a secret key's path prints no value."""
    schema = Schema(All({Secret("password"): str}, _reject_at("password")))
    data = {"password": "hunter2"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "must differ from the old one at 'password'. Got <redacted>"
    )


def test_humanize_redacts_past_a_path_segment_that_cannot_be_hashed() -> None:
    """A path with an unhashable segment cannot be judged and redacts the value."""
    rejecting = _reject_at(["unhashable"], "password")
    schema = Schema(All({Secret("password"): str}, rejecting))
    data = {"password": "hunter2"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value).endswith("Got <redacted>")


def test_humanize_redacts_a_collection_it_does_not_enter() -> None:
    """A deque holding a mapping with a secret key is redacted whole."""
    schema = Schema(All({Secret("password"): str, "history": object}, Length(min=3)))
    data = {"password": "hunter2", "history": deque([{"password": "old-secret"}])}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'history': <redacted>}"
    )


def test_humanize_prints_a_collection_that_holds_no_secret() -> None:
    """A deque with nothing secret in it is printed as it is."""
    schema = Schema(All({Secret("password"): str, "history": object}, Length(min=3)))
    data = {"password": "hunter2", "history": deque([1, 2])}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'history': deque([1, 2])}"
    )


def test_humanize_does_not_read_a_range_into_memory() -> None:
    """A huge range holds only integers and prints as it is, unread."""
    schema = Schema(All({Secret("password"): str, "ids": object}, Length(min=3)))
    data = {"password": "hunter2", "ids": range(10**12)}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'ids': range(0, 1000000000000)}"
    )


def test_humanize_reads_no_more_of_a_collection_than_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A collection longer than the search may visit is redacted, not read whole."""
    monkeypatch.setattr("probatio.humanize._MAX_MASKED_VALUES", 10)
    schema = Schema(All({Secret("password"): str, "history": object}, Length(min=3)))
    data = {"password": "hunter2", "history": deque(range(1000))}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'history': <redacted>}"
    )


class _RefusesToHash(int):
    """A list index whose hash raises something other than a TypeError."""

    def __hash__(self) -> int:
        msg = "not telling"
        raise RuntimeError(msg)


def test_humanize_redacts_past_a_path_segment_whose_hash_raises() -> None:
    """A segment that cannot be compared with the secret keys redacts the value."""
    schema = Schema(All([{Secret("password"): str}], _reject_at(_RefusesToHash(0))))
    data = [{"password": "hunter2"}]

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value).endswith("Got <redacted>")


def test_humanize_asks_no_path_segment_when_no_key_is_secret() -> None:
    """Without a secret key in the schema, a path segment is never hashed."""
    schema = Schema(All([int], _reject_at(_RefusesToHash(0))))

    with pytest.raises(MultipleInvalid) as caught:
        schema([1])

    assert humanize_error([1], caught.value).endswith("Got 1")


class _RefusesToCompare(str):
    """A path segment that hashes like its text and raises when compared."""

    __slots__ = ()

    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        msg = "not comparable"
        raise TypeError(msg)


def test_humanize_redacts_past_a_path_segment_whose_comparison_raises() -> None:
    """A segment that raises a TypeError when compared redacts the value."""
    segment = _RefusesToCompare("password")
    schema = Schema(All({Secret("password"): str}, _reject_at(segment)))
    data = {"password": "hunter2"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert "hunter2" not in humanize_error(data, caught.value)
    assert humanize_error(data, caught.value).endswith("Got <redacted>")


@pytest.mark.parametrize("view", ["keys", "values", "items"])
def test_humanize_redacts_a_view_of_a_mapping_with_a_secret_key(view: str) -> None:
    """A dict view is judged by its mapping, since the view drops the keys."""
    schema = Schema(All({Secret("password"): str, "history": object}, Length(min=3)))
    data = {
        "password": "hunter2",
        "history": getattr({"password": "old-secret"}, view)(),
    }

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'history': <redacted>}"
    )


def test_humanize_prints_a_view_of_a_mapping_without_a_secret_key() -> None:
    """A dict view over nothing secret is printed as it is."""
    schema = Schema(All({Secret("password"): str, "history": object}, Length(min=3)))
    data = {"password": "hunter2", "history": {"user": "bob"}.values()}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'history': dict_values(['bob'])}"
    )


class _ViewOfNothing(MappingView):
    """A mapping view that does not say which mapping it is of."""

    def __init__(self) -> None:
        super().__init__({})


def test_humanize_redacts_a_view_that_names_no_mapping() -> None:
    """A view without a ``mapping`` attribute cannot be judged and is redacted."""
    schema = Schema(All({Secret("password"): str, "history": object}, Length(min=3)))
    data = {"password": "hunter2", "history": _ViewOfNothing()}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "length of value must be at least 3. "
        "Got {'password': <redacted>, 'history': <redacted>}"
    )


def test_humanize_redacts_the_value_under_a_misspelled_secret_key() -> None:
    """A rejected key one typo from a secret key prints the hint, not the value."""
    schema = Schema({Secret("password"): str, "user": str})
    data = {"passwrd": "hunter2", "user": "bob"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "not a valid option, did you mean 'password'? at 'passwrd'. Got <redacted>"
    )


def test_humanize_prints_the_value_under_a_misspelled_plain_key() -> None:
    """A rejected key close to a key that is not secret keeps its value."""
    schema = Schema({Secret("password"): str, "user": str})
    data = {"password": "hunter2", "usr": "bob"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "not a valid option, did you mean 'user'? at 'usr'. Got 'bob'"
    )


class _LoudKey(str):
    """A key that is a string and refuses to be compared or hashed by its own code."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        msg = "not comparable"
        raise TypeError(msg)

    def __hash__(self) -> int:
        return str.__hash__(self)


def test_humanize_reads_a_secret_key_by_its_text_for_a_misspelling() -> None:
    """A secret key that is a str subclass is matched by its characters alone."""
    schema = Schema({Secret(_LoudKey("password")): str, "user": str})
    data = {"passwrd": "hunter2", "user": "bob"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    rejected = next(error for error in caught.value.errors if error.path == ["passwrd"])
    assert humanize_error(data, rejected) == (
        "not a valid option, did you mean 'password'? at 'passwrd'. Got <redacted>"
    )


def test_humanize_prints_the_value_under_a_rejected_key_without_a_hint() -> None:
    """A rejected key close to no key of the schema gets no hint and keeps its value."""
    schema = Schema({Secret("password"): str, "user": str})
    data = {"password": "hunter2", "user": "bob", "zzz": "plain"}

    with pytest.raises(MultipleInvalid) as caught:
        schema(data)

    assert humanize_error(data, caught.value) == (
        "not a valid option at 'zzz'. Got 'plain'"
    )


def test_unordered_masks_the_secret_in_the_item_it_quotes() -> None:
    """The unmatched item an ``Unordered`` error names has its secret redacted."""
    schema = Schema(Unordered([{Secret("password"): str, "user": str}, int]))

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": "hunter2", "user": "bob", "typo": 1}, 2])

    masked = "{'password': <redacted>, 'user': 'bob', 'typo': 1}"
    error = caught.value.errors[0]
    assert str(error) == f"item 0 ({masked}) does not match any validator"
    assert error.as_dict()["placeholders"] == {"position": 0, "item": masked}
    assert "hunter2" not in repr(pickle.loads(pickle.dumps(caught.value)).errors)  # noqa: S301


def test_unordered_keeps_an_item_without_a_secret_as_it_is() -> None:
    """An unmatched item that holds no secret stays the value it was."""
    schema = Schema(Unordered([{Secret("password"): str}, int]))

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": "hunter2"}, "two"])

    assert caught.value.errors[0].placeholders == {"position": 1, "item": "two"}


def test_unordered_keeps_its_own_message_and_masks_the_placeholder() -> None:
    """A custom ``msg`` is kept, and the quoted item is masked all the same."""
    schema = Schema(Unordered([{Secret("password"): str}, int], msg="no match"))

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": 1}, 2])

    error = caught.value.errors[0]
    assert str(error) == "no match"
    assert error.as_dict()["placeholders"]["item"] == "{'password': <redacted>}"


@dataclass(frozen=True)
class _Login:
    """A hashable object that holds a secret by attribute."""

    user: str
    password: str


def test_unique_masks_the_duplicates_it_lists() -> None:
    """A duplicate that holds a secret is listed as ``<redacted>``."""
    login = Object({Secret("password"): str, "user": str}, cls=_Login)
    schema = Schema(All([login], Unique()))

    with pytest.raises(MultipleInvalid) as caught:
        schema([_Login("bob", "hunter2"), _Login("bob", "hunter2")])

    error = caught.value.errors[0]
    assert str(error) == "contains duplicate items: [<redacted>]"
    assert error.as_dict()["placeholders"] == {"items": ["<redacted>"]}


def test_unique_keeps_duplicates_without_a_secret_as_they_are() -> None:
    """Duplicates that hold no secret are listed as the values they are."""
    schema = Schema({Secret("password"): str, "tags": Unique()})

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": "hunter2", "tags": ["a", "a"]})

    assert caught.value.errors[0].placeholders == {"items": ["a"]}


def test_unique_items_masks_the_duplicates_it_lists() -> None:
    """JSON Schema ``uniqueItems`` lists a duplicate mapping with its secret masked."""
    unique_items = from_json_schema({"type": "array", "uniqueItems": True})
    schema = Schema(All([{Secret("password"): str, "user": str}], unique_items))

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": "hunter2", "user": "bob"}] * 2)

    assert str(caught.value) == (
        "contains duplicate items: [{'password': <redacted>, 'user': 'bob'}]"
    )


def test_a_message_read_before_the_schema_returns_is_rendered_again() -> None:
    """A message rendered inside the schema does not keep the secret it quoted."""
    unique_items = from_json_schema({"type": "array", "uniqueItems": True})
    read: list[str] = []

    def reads_the_message(value: Any) -> Any:
        try:
            return unique_items(value)
        except Invalid as error:
            read.append(str(error))
            raise

    schema = Schema(All([{Secret("password"): str}], reads_the_message))

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": "hunter2"}] * 2)

    assert read == ["contains duplicate items: [{'password': 'hunter2'}]"]
    assert str(caught.value) == "contains duplicate items: [{'password': <redacted>}]"


def test_an_error_without_the_quoted_placeholder_is_left_alone() -> None:
    """A validator's own error under a quoting key, with nothing quoted, passes."""

    def rejects(_: Any) -> Any:
        msg = "nope"
        raise Invalid(msg, translation_key="element_not_valid")

    schema = Schema(All({Secret("password"): str}, rejects))

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": "hunter2"})

    assert caught.value.errors[0].placeholders == {}


def test_a_quoted_item_that_cannot_be_read_is_redacted() -> None:
    """A quoted item that raises when classified reads ``<redacted>``."""

    def rejects(_: Any) -> Any:
        raise Invalid(
            translation_key="element_not_valid",
            placeholders={"position": 0, "item": _RefusesItsClass()},
        )

    schema = Schema(All({Secret("password"): str}, rejects))

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": "hunter2"})

    assert str(caught.value) == "item 0 (<redacted>) does not match any validator"


def test_an_outer_schema_redacts_an_item_an_inner_schema_masked_for_fewer_keys() -> (
    None
):
    """An item masked by a nested schema is redacted whole for an outer secret key."""
    inner = Schema(Unordered([{Secret("password"): str, "token": str}, int]))
    schema = Schema({Secret("token"): str, "logins": inner})

    with pytest.raises(MultipleInvalid) as caught:
        schema({"token": "t0p", "logins": [{"password": 1, "token": "s3cret"}, 2]})

    assert str(caught.value) == (
        "item 0 (<redacted>) does not match any validator at 'logins'"
    )


def test_an_outer_schema_keeps_an_item_masked_for_the_same_keys() -> None:
    """An item a nested schema masked stays readable when no secret key is added."""
    inner = Schema(Unordered([{Secret("password"): str, "user": str}, int]))
    schema = Schema({"logins": inner})

    with pytest.raises(MultipleInvalid) as caught:
        schema({"logins": [{"password": 1, "user": "bob"}, 2]})

    assert str(caught.value) == (
        "item 0 ({'password': <redacted>, 'user': 'bob'}) does not match any validator"
        " at 'logins'"
    )


def test_the_error_a_custom_message_is_raised_from_is_masked_too() -> None:
    """The original error chained under an ``All`` with a ``msg`` quotes no secret."""
    unordered = Unordered([{Secret("password"): str}, int])
    schema = Schema(All(unordered, msg="bad"))

    with pytest.raises(MultipleInvalid) as caught:
        schema([{"password": 1}, "two"])

    cause = caught.value.errors[0].__cause__
    assert isinstance(cause, MultipleInvalid)
    assert str(cause.errors[0]) == (
        "item 0 ({'password': <redacted>}) does not match any validator"
    )


def test_some_of_joins_its_branch_messages_again_once_they_are_masked() -> None:
    """A message ``SomeOf`` joined from a branch that quotes a secret is masked."""
    login = Object({Secret("password"): str, "user": str}, cls=_Login)
    schema = Schema(All([login], SomeOf([Unique(), All(Unique())], min_valid=1)))

    with pytest.raises(MultipleInvalid) as caught:
        schema([_Login("bob", "hunter2"), _Login("bob", "hunter2")])

    error = caught.value.errors[0]
    joined = (
        "contains duplicate items: [<redacted>], contains duplicate items: [<redacted>]"
    )
    assert str(error) == joined
    assert error.as_dict()["message"] == joined
    assert "hunter2" not in repr(pickle.loads(pickle.dumps(caught.value)).errors)  # noqa: S301


def test_some_of_inside_some_of_is_joined_again_as_well() -> None:
    """A ``SomeOf`` branch of a ``SomeOf`` has its own joined message masked first."""
    login = Object({Secret("password"): str, "user": str}, cls=_Login)
    inner = SomeOf([Unique()], min_valid=1)
    schema = Schema(All([login], SomeOf([inner, int], min_valid=1)))

    with pytest.raises(MultipleInvalid) as caught:
        schema([_Login("bob", "hunter2"), _Login("bob", "hunter2")])

    assert str(caught.value) == ("contains duplicate items: [<redacted>], expected int")


def test_some_of_keeps_no_branch_errors_when_none_quotes_the_input() -> None:
    """A ``SomeOf`` error holds on to its branch errors only when one quotes input."""
    schema = Schema(
        {Secret("password"): str, "port": SomeOf([int, float], min_valid=1)}
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": "hunter2", "port": "x"})

    error = caught.value.errors[0]
    assert error._joined is None
    assert str(error) == "expected int, expected float at 'port'"


def test_leaf_errors_passes_a_collection_that_holds_itself_once() -> None:
    """A collection that holds itself, and an error held twice, are read once."""
    error = Invalid("bad")
    collection = MultipleInvalid([error, error])
    collection.errors.append(collection)

    assert leaf_errors([collection]) == [error]


def test_a_secret_error_keeps_none_of_the_branches_some_of_joined() -> None:
    """A ``SomeOf`` error under a secret key is scrubbed, joined branches and all."""
    schema = Schema({Secret("password"): SomeOf([Unique()], min_valid=1)})

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": ["hunter2", "hunter2"]})

    error = caught.value.errors[0]
    assert error._joined is None
    assert str(error) == "not a valid value at 'password'"
    assert error.as_dict()["message"] == "not a valid value"


def _unique_password(data: dict[str, Any]) -> dict[str, Any]:
    """Check the password list from next to the mapping, with a path of its own."""
    try:
        Unique()(data["password"])
    except Invalid as error:
        error.prepend(["password"])
        raise

    return data


def test_a_quote_at_a_path_that_passes_a_secret_key_is_redacted_whole() -> None:
    """A sibling validator's error at a secret key's path quotes nothing of it."""
    schema = Schema(All({Secret("password"): [str]}, _unique_password))

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": ["hunter2", "hunter2"]})

    error = caught.value.errors[0]
    assert str(error) == "contains duplicate items: <redacted> at 'password'"
    assert error.as_dict()["placeholders"] == {"items": "<redacted>"}


def test_a_joined_quote_at_a_path_that_passes_a_secret_key_is_redacted_whole() -> None:
    """Branches ``SomeOf`` joined under a secret key's path are redacted whole."""

    def some_unique_password(data: dict[str, Any]) -> dict[str, Any]:
        try:
            SomeOf([Unique()], min_valid=1)(data["password"])
        except Invalid as error:
            error.prepend(["password"])
            raise

        return data

    schema = Schema(All({Secret("password"): [str]}, some_unique_password))

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": ["hunter2", "hunter2"]})

    assert str(caught.value) == "contains duplicate items: <redacted> at 'password'"


def test_a_custom_message_wrapper_of_a_quote_under_a_secret_key_is_redacted() -> None:
    """An ``All`` with a ``msg`` copies the quote without its path, and still masks it."""
    schema = Schema(All({Secret("password"): [str]}, _unique_password, msg="bad"))

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": ["hunter2", "hunter2"]})

    error = caught.value.errors[0]
    assert str(error) == "bad"
    assert error.as_dict()["placeholders"] == {"items": "<redacted>"}


def test_the_cause_of_a_wrapper_under_a_secret_key_is_redacted_whole() -> None:
    """The error a wrapper at a secret key's path was raised from is redacted too."""

    def unique_password(data: dict[str, Any]) -> dict[str, Any]:
        try:
            All(Unique(), msg="bad")(data["password"])
        except Invalid as error:
            error.prepend(["password"])
            raise

        return data

    schema = Schema(All({Secret("password"): [str]}, unique_password))

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": ["hunter2", "hunter2"]})

    error = caught.value.errors[0]
    assert error.as_dict()["placeholders"] == {"items": "<redacted>"}
    assert "hunter2" not in "".join(traceback.format_exception(error))


def test_an_error_met_again_under_a_secret_key_is_read_again() -> None:
    """An error first reached as a plain member is masked when its wrapper tells."""
    duplicates = Invalid(
        translation_key="contains_duplicate_items", placeholders={"items": ["hunter2"]}
    )

    def rejects(_: Any) -> Any:
        wrapper = Invalid("bad", path=["password"])
        wrapper.__cause__ = duplicates
        raise MultipleInvalid([wrapper, duplicates])

    schema = Schema(All({Secret("password"): [str]}, rejects))

    with pytest.raises(MultipleInvalid):
        schema({"password": ["hunter2"]})

    assert str(duplicates) == "contains duplicate items: <redacted>"


def test_the_cause_of_a_branch_some_of_kept_is_masked_too() -> None:
    """The error a kept ``SomeOf`` branch was raised from quotes no secret."""
    login = Object({Secret("password"): str, "user": str}, cls=_Login)
    branch = All(Unique(), msg="not unique")
    schema = Schema(All([login], SomeOf([branch], min_valid=1)))

    with pytest.raises(MultipleInvalid) as caught:
        schema([_Login("bob", "hunter2"), _Login("bob", "hunter2")])

    joined = caught.value.errors[0]._joined
    assert joined is not None
    assert str(joined[0].__cause__) == "contains duplicate items: [<redacted>]"


def test_some_of_joins_again_after_a_branch_is_masked_through_its_cause() -> None:
    """A branch that only its cause places under a secret key is joined masked."""

    def quotes_the_password(data: dict[str, Any]) -> dict[str, Any]:
        placed = Invalid("bad", path=["password"])
        raise Invalid(
            translation_key="contains_duplicate_items",
            placeholders={"items": [data["password"]]},
        ) from placed

    schema = Schema(
        All({Secret("password"): str}, SomeOf([quotes_the_password], min_valid=1))
    )

    with pytest.raises(MultipleInvalid) as caught:
        schema({"password": "hunter2"})

    error = caught.value.errors[0]
    assert str(error) == "contains duplicate items: <redacted>"
    assert error.as_dict()["message"] == "contains duplicate items: <redacted>"
