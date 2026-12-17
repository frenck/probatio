"""The compiled runtime validators: the mapping and sequence engines.

A compiled ``Schema`` is built from these. Each holds pre-compiled per-key or
per-element checks (plain callables) and runs them against data, collecting
errors into a ``MultipleInvalid``. They never import ``Schema``, so the engine
sits below the public class that assembles them.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, cast

from probatio._messages import plain_string, plain_strings, safe_repr
from probatio.error import (
    DictInvalid,
    ExclusiveInvalid,
    ExtraKeysInvalid,
    InclusiveInvalid,
    Invalid,
    MultipleInvalid,
    ObjectInvalid,
    RequiredFieldInvalid,
    SchemaError,
    SequenceTypeInvalid,
    TypeInvalid,
)
from probatio.markers import (
    UNDEFINED,
    Alias,
    Exclusive,
    Inclusive,
    Optional,
    Required,
    Undefined,
    VirtualPathComponent,
)

# How a mapping schema treats keys that are not in the schema.
PREVENT_EXTRA = 0  # reject them (the default)
ALLOW_EXTRA = 1  # keep them as-is
REMOVE_EXTRA = 2  # drop them from the result

# What a callable policy may answer for a key. A set, so ``True`` and ``False``
# (equal to ``ALLOW_EXTRA`` and ``PREVENT_EXTRA``) are in it, like any int that
# equals one of the three.
_EXTRA_DECISIONS = frozenset({PREVENT_EXTRA, ALLOW_EXTRA, REMOVE_EXTRA})

# An ``extra=`` policy once read: one of the constants, or a callable that picks
# one per unknown key (a Probatio extension; voluptuous takes only the constants).
type ExtraPolicy = int | Callable[[Any], int]


def extra_policy(extra: Any) -> ExtraPolicy:
    """Read an ``extra=`` argument as the extra-key policy it names.

    voluptuous runs it through ``int()`` when the schema is built, so ``True`` and
    ``"1"`` mean ``ALLOW_EXTRA``, and a value ``int()`` refuses raises its
    ``TypeError`` or ``ValueError`` there and then, not on the first unknown key.
    An int that names no policy rejects unknown keys, as ``PREVENT_EXTRA`` does.

    A callable is kept as it is: it decides per unknown key. A class is callable
    too, but voluptuous hands it to ``int()`` and so does this, which keeps
    ``extra=int`` the ``TypeError`` it always was.
    """
    if callable(extra) and not isinstance(extra, type):
        return cast("Callable[[Any], int]", extra)
    return int(extra)


def same_extra_policy(policy: ExtraPolicy, other: ExtraPolicy) -> bool:
    """Whether two extra-key policies are the same policy.

    Constants compare by value. A callable is only ever itself: its own ``==``
    may claim to equal a constant (a callable ``int`` subclass does) while it
    decides something else per key.
    """
    if callable(policy) or callable(other):
        return policy is other

    return policy == other


type CompiledSchema = Callable[[Any], Any]

# The markers that carry a ``default`` (``Inclusive`` and ``Exclusive`` are
# ``Optional``).
type DefaultMarker = Required | Optional | Alias

# The marker classes Probatio defines. None of them puts ``default`` on the
# class, so an instance of exactly one of these holds a stored default that is
# safe to read whenever, where a subclass may compute it in a property.
_OWN_DEFAULT_MARKERS = frozenset({Required, Optional, Inclusive, Exclusive, Alias})


def stores_its_default(marker: DefaultMarker) -> bool:
    """Whether ``marker`` is exactly one of Probatio's own marker classes.

    A class with a custom metaclass is never one of them, and the metaclass may
    make it unhashable or equal to another class, so it is turned away before the
    set is asked.
    """
    marker_type = type(marker)
    return type(marker_type) is type and marker_type in _OWN_DEFAULT_MARKERS


# Shared empty set for the common mapping that has no secret keys, so building one
# does not allocate a fresh frozenset per compiled mapping.
_NO_SECRET_KEYS: frozenset[Any] = frozenset()


def _is_missing_key(error: Invalid) -> bool:
    """Whether an error under a secret key is the engine's own missing-key error.

    Its message is the catalog's or the schema author's (a marker ``msg``), never
    the value, so redaction only flags it: the message stays readable instead of
    being scrubbed down to "not a valid value", and ``humanize_error`` still
    shows ``<redacted>``, because the data it is handed may hold the value (an
    alias that refused its canonical name, or an earlier step that removed it).

    This is asked, not inferred. The error must be the one the engine builds for
    an absent key: a value validator can raise ``RequiredFieldInvalid`` too
    (``AtLeastOne`` does), about a value or a default that is there. And it must
    sit at exactly ``[key]``: a nested mapping's error keeps its tag when the
    parent key is prefixed, and then the parent's value (a default) is there.
    """
    return (
        len(error.path) == 1
        and isinstance(error, RequiredFieldInvalid)
        and error._absent_key  # noqa: SLF001
    )


def _type_error(expected: str, path: list[Any], error_type: str | None) -> TypeInvalid:
    """Build the error a failed type check raises (only hit when it fails).

    Every engine loop that inlines the isinstance builds it here, with the path
    and error type the engine's tagging would have added, so inlining is
    invisible to callers. The compiled checks (``_TypeCheck``, ``_FloatCheck``)
    build the same error inline, because a mixed ``Any`` hits them on valid input.
    """
    return TypeInvalid(
        path=path,
        error_type=error_type,
        context={"expected": expected},
        translation_key="expected_type",
        placeholders={"expected": expected},
    )


class _Candidate(NamedTuple):
    """A compiled mapping key: how to match it and how to validate its value."""

    key_schema: Any
    check_key: CompiledSchema
    check_value: CompiledSchema
    required: bool
    # The marker whose ``default`` fills this key in when it is absent, or None
    # for a key that is never filled in (a bare key, ``Remove``, ``Forbidden``, or
    # an optional marker with no default; see ``reads_default_live``). The marker
    # is held, not its default, because the default is read when the key is
    # found missing, the way voluptuous reads it: once per missing key, never
    # for a key that is present. A subclass may compute ``default`` in a
    # property and a default may be reassigned after the build, so the read is
    # user code, and whatever it raises propagates unchanged. It is a plain
    # attribute read at each site, not ``getattr`` with a fallback, which would
    # turn an ``AttributeError`` from such a property into "no default".
    default_marker: DefaultMarker | None
    remove: bool
    is_literal: bool
    forbidden: bool = False
    # This key's value is a secret: redact it from error output on failure.
    secret: bool = False
    exclusive_group: str | None = None
    inclusive_group: str | None = None
    msg: str | None = None
    # The type a plain type-valued key checks (``{"a": int}``), so the hot loop
    # can inline the isinstance; None when the value needs a real validator call.
    value_type: type | None = None
    # The type a plain type *key* matches (``{str: int}``), so an open mapping can
    # inline the key isinstance instead of calling and catching the key check.
    key_type: type | None = None
    # For a complex required key (``Required(Any("a", "b"))``): the candidate keys,
    # so a "none present" failure reports "at least one of [...] is required".
    complex_keys: list[Any] | None = None
    # For an Exclusive member built with ``required=True``: the group must hold
    # exactly one key, so an empty group is an error.
    exclusive_required: bool = False
    # For an ``Alias`` key: the input names accepted for this candidate, in
    # declaration order. Empty for a normal key. The value arriving under any of
    # these names is validated and stored under ``key_schema`` (the canonical).
    alias_input_names: tuple[Any, ...] = ()
    # The raw value schema this candidate compiled (the ``int``, ``Range(...)``,
    # ``All(...)`` written in the schema), kept so the code generator can inline
    # known validators instead of calling their compiled closures. Its lists are
    # copies taken at build time, so a caller mutating the list it passed in
    # cannot make the generated code disagree with ``check_value``. ``None`` for
    # a candidate the generator never sees (the Extra catch-all).
    value_schema: Any = None


def _decided_policy(decide: Callable[[Any], object], key: Any) -> int:
    """Ask a callable ``extra=`` policy what to do with ``key``, and check its answer.

    Anything but one of the three constants (or an int equal to one, so ``True``
    and ``False`` count) is a bug in the callable, not in the data, so it raises
    ``SchemaError`` rather than an ``Invalid`` a caller would show as a validation
    failure. A ``None`` from a callable that forgot to return is the case this
    exists for.
    """
    decision = decide(key)
    if isinstance(decision, int) and decision in _EXTRA_DECISIONS:
        return decision

    message = (
        f"extra= callable {safe_repr(decide)} returned {safe_repr(decision)} "
        f"for key {safe_repr(key)}; "
        "it must return ALLOW_EXTRA, REMOVE_EXTRA or PREVENT_EXTRA"
    )
    raise SchemaError(message)


class _MappingValidator:
    """Validate a mapping against an ordered set of compiled key candidates."""

    def __init__(
        self,
        candidates: list[_Candidate],
        extra: ExtraPolicy,
        invalid_msg: str = "dictionary value",
    ) -> None:
        """Index literal keys for O(1) lookup; keep validator keys as a list.

        ``invalid_msg`` tags a leaf value error; it is ``dictionary value`` for a
        mapping and ``object value`` when validating object attributes.
        """
        self._candidates = candidates
        self._extra = extra
        # A callable policy, read only once a key has gone unmatched, so a payload
        # the schema fully covers never asks it. Being callable is what decides,
        # as in ``extra_policy``: a callable int subclass is a callable here too.
        # The constant the unmatched-key branch compares is kept apart (``None``
        # under a callable), so a callable whose ``==`` claims to equal a
        # constant is still asked rather than taken for that constant.
        self._decide_extra: Callable[[Any], object] | None = (
            extra if callable(extra) else None
        )
        self._constant_extra: int | None = None if callable(extra) else extra
        self._invalid_msg = invalid_msg
        # Everything the validator needs is derived from the candidate list in one
        # pass; the structures below were six separate walks, but each candidate's
        # attributes are read once here instead. What each piece is:
        #
        # ``_literal``: literal keys matched by an exact dict lookup (the common,
        #   fast path); a key not found there falls back to the validator keys
        #   (types and callables) tried one by one, so literals take precedence.
        # ``_literal_fast``: a flat tuple per literal key that is neither Forbidden
        #   nor Remove (the overwhelming case), holding exactly what the per-key
        #   validation loop reads (position, inlined value type, value check) so it
        #   skips the forbidden/remove branches.
        # ``_key_names``: the literal string keys a caller could legitimately give,
        #   the pool for "did you mean ...?" on an unknown key (Remove/Forbidden
        #   excluded; suggesting a dropped or must-be-absent key would be wrong).
        # ``_finalizers``: the candidates that can apply a default or report a
        #   missing required key; a mapping of purely optional keys with no default
        #   needs none, so it skips seen-tracking and finalization entirely.
        # ``exclusive``/``inclusive``: group member lists, built once so a grouped
        #   validation does not rebuild them per call.
        self._literal: dict[Any, tuple[int, _Candidate]] = {}
        self._validators: list[tuple[int, _Candidate]] = []
        self._literal_fast: dict[Any, tuple[int, type | None, CompiledSchema]] = {}
        key_names: list[str] = []
        self._finalizers: list[tuple[int, _Candidate]] = []
        exclusive: dict[str, list[int]] = defaultdict(list)
        inclusive: dict[str, list[int]] = defaultdict(list)
        alias_candidates: list[_Candidate] = []
        # Literal keys whose value is a secret. A failure under one is redacted in
        # a single post-pass over the collected errors, so the hot success path and
        # the per-value error paths stay untouched. Secret keys are always literal
        # (the compiler rejects ``Secret`` around a type or callable key).
        secret_keys: list[Any] = []
        for index, candidate in enumerate(candidates):
            key = candidate.key_schema
            if candidate.secret:
                secret_keys.append(key)
            if candidate.is_literal:
                self._literal[key] = (index, candidate)
                if not candidate.forbidden and not candidate.remove:
                    self._literal_fast[key] = (
                        index,
                        candidate.value_type,
                        candidate.check_value,
                    )
                    if isinstance(key, str):
                        key_names.append(key)
            else:
                self._validators.append((index, candidate))
            if candidate.exclusive_group is not None:
                exclusive[candidate.exclusive_group].append(index)
            if candidate.inclusive_group is not None:
                inclusive[candidate.inclusive_group].append(index)
            if candidate.required or (
                candidate.is_literal
                and candidate.default_marker is not None
                # An Exclusive member's default is group-level: it fills in only
                # when the whole group is empty, applied in the group pass, not
                # here where it would fire whenever this one key is absent.
                and candidate.exclusive_group is None
            ):
                self._finalizers.append((index, candidate))
            if candidate.alias_input_names:
                alias_candidates.append(candidate)

        # A tuple, so an error can hold it as its suggestion pool without a
        # defensive copy per raise (the exclusion filter is applied lazily there).
        self._key_names = tuple(key_names)
        self._secret_keys = frozenset(secret_keys) if secret_keys else _NO_SECRET_KEYS
        self._exclusive_groups = list(exclusive.items())
        self._inclusive_groups = list(inclusive.items())
        self._has_groups = bool(self._exclusive_groups or self._inclusive_groups)
        self._track_seen = bool(self._finalizers) or self._has_groups
        self._build_alias_index(alias_candidates)

    def __deepcopy__(self, memo: dict[int, Any]) -> _MappingValidator:
        """Share this validator with the copy instead of copying it.

        The validator reads each marker's ``default`` live, so whichever markers
        it holds are the ones a schema reads. The cold engine and the generated
        one must read the same markers: a generated validator is a function,
        which ``deepcopy`` always shares, so the interpreted one is shared too.
        Otherwise a deep copy would read copies of the markers until it turned
        hot, and the original's from then on. Sharing is safe because a
        validator is never changed after it is built. A deep copy of a schema
        reads the original's markers, the same as in voluptuous.
        """
        return self

    def _build_alias_index(self, alias_candidates: list[_Candidate]) -> None:
        """Map each alias input name to its canonical key (rare; needs the literals).

        An accepted input name is renamed to the candidate's canonical key in a
        pre-pass, so the candidate machinery never sees the aliases.
        ``_alias_lookup`` maps an input name to its canonical and rank (declaration
        order, first-present-wins); ``_alias_claimed`` is every name an alias spec
        owns, so a leftover one (a superseded alias, or a canonical under
        ``accept_canonical=False``) is dropped rather than passed through as an
        unknown key. The collision checks need the full ``_literal`` map.
        """
        self._alias_lookup: dict[Any, tuple[Any, int]] = {}
        self._alias_claimed: set[Any] = set()
        for candidate in alias_candidates:
            canonical = candidate.key_schema
            self._alias_claimed.add(canonical)
            for rank, name in enumerate(candidate.alias_input_names):
                if name in self._alias_lookup:
                    message = f"alias {name!r} is used by more than one key"
                    raise SchemaError(message)
                if name != canonical and name in self._literal:
                    message = f"alias {name!r} collides with another key in the schema"
                    raise SchemaError(message)
                self._alias_lookup[name] = (canonical, rank)
                self._alias_claimed.add(name)

    def __call__(self, data: Any) -> dict[Any, Any]:  # noqa: PLR0912
        """Validate the mapping, gathering every error into one MultipleInvalid."""
        # A plain dict is the common, hot case, so it short-circuits first.
        # Anything else implementing the Mapping protocol (a MappingProxyType, a
        # multidict, a custom mapping) is validated too, returning a plain dict;
        # voluptuous accepts only dict, so this is a documented superset
        # (carry-forward of voluptuous issue #299). A non-Mapping is rejected.
        if not isinstance(data, dict) and not isinstance(data, Mapping):
            raise DictInvalid(translation_key="expected_mapping")

        # Preserve real dict subclasses, matching voluptuous. Other Mapping
        # implementations validate too, but rebuild as a plain dict.
        data_type = type(data)

        if self._alias_lookup:
            data = self._resolve_aliases(data)

        out: dict[Any, Any] = (
            {} if data_type is dict or not issubclass(data_type, dict) else data_type()
        )
        errors: list[Invalid] = []
        try:
            # Track matches by candidate position. A bytearray is cheaper than a set
            # here and lets the finalizer distinguish invalid keys from absent ones.
            seen: bytearray | None = (
                bytearray(len(self._candidates)) if self._track_seen else None
            )

            # Inline the literal-key fast path. More complex keys fall back to helpers.
            fast_get = self._literal_fast.get
            literal_get = self._literal.get
            for key, value in data.items():
                entry = fast_get(key)
                if entry is not None:
                    index, value_type, check_value = entry
                    if seen is not None:
                        seen[index] = 1
                    if value_type is not None:
                        # Inlined ``{"k": <type>}``: isinstance, no validator call.
                        if isinstance(value, value_type):
                            out[key] = value
                        else:
                            errors.append(
                                _type_error(
                                    value_type.__name__, [key], self._invalid_msg
                                ),
                            )
                        continue
                    try:
                        out[key] = check_value(value)
                    except Invalid as exc:
                        self._collect(key, exc, errors)
                    continue
                match = literal_get(key)
                if match is None:
                    self._match_validator(key, value, out, errors, seen)
                    continue
                # Only Forbidden and Remove literal keys reach here; plain literal
                # keys took the fast path above. ``_apply`` raises the forbidden
                # error or validates the Remove value, and a Remove whose value fails
                # has not consumed the key, so the type/callable candidates get a
                # turn (a ``str: str`` may take it) and ``_match_validator`` applies
                # the extra-key policy if none match.
                index, candidate = match
                if not self._apply(
                    key, key, value, index, candidate, out, errors, seen
                ):
                    self._match_validator(key, value, out, errors, seen)

            if seen is not None:
                self._finalize(out, errors, seen)
            if self._has_groups and seen is not None:
                self._check_groups(out, errors, seen)

            if errors:
                if self._secret_keys:
                    self._redact_secrets(errors)
                # A copy, so emptying the list below leaves ``args`` intact.
                raise MultipleInvalid(list(errors))

            return out
        finally:
            # On every way out, a raising default factory included; see ``Invalid``.
            errors.clear()

    def _redact_secrets(self, errors: list[Invalid]) -> None:
        """Mark every error under a secret key, which scrubs it of the value.

        An error's leading path element is the top-level key it happened under, so
        an error anywhere in a secret key's value (a leaf, or deep in a nested
        structure) is caught by matching ``path[0]`` against the secret keys. A
        collection a validator nested by hand is marked as a whole, which marks
        every error inside it. This runs only when validation has already failed,
        so it never touches the hot success path.
        """
        for error in errors:
            path = error.path
            if not path or path[0] not in self._secret_keys:
                continue

            if _is_missing_key(error):
                # Flag without scrubbing: there is nothing in it to scrub.
                error._secret = True  # noqa: SLF001
            else:
                error.secret = True

    def _resolve_aliases(self, data: Mapping[Any, Any]) -> dict[Any, Any]:
        """Rename accepted alias names to their canonical keys.

        Among the alias names present for one canonical, the lowest rank
        (earliest in declaration order) wins, regardless of input order. A name an
        alias spec owns but did not win (a superseded alias, or a canonical that is
        not an accepted input name) is dropped; every other key passes through.
        """
        lookup = self._alias_lookup
        claimed = self._alias_claimed
        normalized: dict[Any, Any] = {}
        chosen: dict[Any, tuple[int, Any]] = {}

        for key, value in data.items():
            info = lookup.get(key)
            if info is not None:
                canonical, rank = info
                previous = chosen.get(canonical)
                if previous is None or rank < previous[0]:
                    chosen[canonical] = (rank, value)
            elif key not in claimed:
                normalized[key] = value

        for canonical, (_, value) in chosen.items():
            normalized[canonical] = value

        return normalized

    def _match_validator(
        self,
        key: Any,
        value: Any,
        out: dict[Any, Any],
        errors: list[Invalid],
        seen: bytearray | None,
    ) -> None:
        """Match a key that is not a literal against the type/callable key schemas."""
        # The first key error is kept (a deeper one wins) so an unmatched key
        # reports why its key was rejected, the way voluptuous does, instead of a
        # generic extra-key error.
        key_error: Invalid | None = None
        try:
            for index, candidate in self._validators:
                key_type = candidate.key_type
                if key_type is not None:
                    # Inlined type key (``{str: int}``): isinstance, no key-check call.
                    if isinstance(key, key_type):
                        if self._apply(
                            key, key, value, index, candidate, out, errors, seen
                        ):
                            return
                        # A Remove key matched but its value did not validate: keep
                        # trying the remaining candidates (a ``str: str`` may take it).
                        continue
                    if key_error is None:
                        key_error = _type_error(key_type.__name__, [], None)
                    continue
                try:
                    new_key = candidate.check_key(key)
                except Invalid as exc:
                    if key_error is None or len(exc.path) > len(key_error.path):
                        key_error = exc
                    continue
                if self._apply(
                    key, new_key, value, index, candidate, out, errors, seen
                ):
                    return

            self._unmatched(key, value, key_error, out, errors)
        finally:
            # A rejected key check leaves its error here; see ``Invalid``.
            del key_error

    def _apply(  # noqa: PLR0913, PLR0917
        self,
        key: Any,
        out_key: Any,
        value: Any,
        index: int,
        candidate: _Candidate,
        out: dict[Any, Any],
        errors: list[Invalid],
        seen: bytearray | None,
    ) -> bool:
        """Validate a matched pair; return whether the candidate handled the key.

        ``key`` is the key as the input holds it, and every error path names it.
        ``out_key`` is the key the validated value is stored under: what a key
        validator returned (``Coerce(int)`` turns ``"1"`` into ``1``), or ``key``
        itself. An error must point at the input, where ``[1]`` does not exist,
        so it reports ``["1"]``, as voluptuous does.

        Returns ``True`` once the pair is stored, removed, or reported. Returns
        ``False`` only when a ``Remove`` key matched but its value did not
        validate, so the key is not consumed and the caller keeps looking (another
        candidate may match, or the extra-key policy applies).
        """
        if candidate.forbidden:
            # A Forbidden key matched (here via a type/callable key schema): its
            # presence alone is the error, so the value is never validated.
            errors.append(self._forbidden_error(key, candidate))
            return True
        if candidate.remove:
            # A Remove key still validates its value (voluptuous semantics): only
            # a value that validates is dropped. A value that fails leaves the key
            # unmatched, so another candidate may take it (``Remove(str): int``
            # alongside ``str: str``), or the extra-key policy applies.
            try:
                candidate.check_value(value)
            except Invalid:
                return False
            if seen is not None:
                seen[index] = 1
            return True
        if seen is not None:
            seen[index] = 1
        value_type = candidate.value_type
        if value_type is not None:
            # Inlined type value (the ``int`` of ``{str: int}``): no value call.
            if isinstance(value, value_type):
                out[out_key] = value
            else:
                errors.append(
                    _type_error(value_type.__name__, [key], self._invalid_msg)
                )
            return True
        try:
            out[out_key] = candidate.check_value(value)
        except Invalid as exc:
            self._collect(key, exc, errors)
        return True

    @staticmethod
    def _forbidden_error(key: Any, candidate: _Candidate) -> Invalid:
        """Build the error for a key that a Forbidden marker says must be absent."""
        return Invalid(
            candidate.msg,
            path=[key],
            code="forbidden_key",
            translation_key="key_not_allowed",
        )

    def _store(
        self,
        key: Any,
        value: Any,
        check: CompiledSchema,
        out: dict[Any, Any],
        errors: list[Invalid],
    ) -> None:
        """Validate and store a value, prefixing any error with its key."""
        try:
            out[key] = check(value)
        except Invalid as exc:
            self._collect(key, exc, errors)

    def _collect(self, key: Any, exc: Invalid, errors: list[Invalid]) -> None:
        """Prefix a failed value's error(s) with its key and gather them."""
        # MultipleInvalid is an Invalid, so one branch covers both a bare leaf
        # error and a sub-schema's collected errors.
        leaf = exc.errors if isinstance(exc, MultipleInvalid) else [exc]
        for error in leaf:
            # voluptuous tags a *leaf* value error "dictionary value" (or "object
            # value" for an Object) via ``error_type``. The attribute is kept for
            # compatibility even though str() no longer renders it (ADR-015). A
            # leaf is recognized by its still-empty path; an error that already
            # descended into a nested structure keeps its own type.
            if not error.path and error.error_type is None:
                error.error_type = self._invalid_msg
            error.prepend([key])
            errors.append(error)

    def _unmatched(
        self,
        key: Any,
        value: Any,
        key_error: Invalid | None,
        out: dict[Any, Any],
        errors: list[Invalid],
    ) -> None:
        """Handle a key that matched no candidate, mirroring voluptuous's order.

        ``ALLOW_EXTRA`` keeps the pair, ``REMOVE_EXTRA`` drops it; both win over a
        wildcard key validator's rejection (``key_error``), because an unmatched
        key under those policies is not an error regardless of why it failed to
        match (voluptuous 0.16.0, PR #524). Otherwise (``PREVENT_EXTRA``) the key
        validator's own rejection is reported, or the generic extra-key error when
        no validator had an opinion.

        A callable policy is asked only once neither constant that keeps or drops
        a key applies, so a schema built with one of those pays nothing for it.
        """
        extra = self._constant_extra
        if extra == ALLOW_EXTRA:
            out[key] = value
        elif extra == REMOVE_EXTRA:
            return
        elif (decide := self._decide_extra) is not None:
            self._unmatched_decided(decide, key, value, key_error, out, errors)
        else:
            self._reject_unmatched(key, key_error, errors)

    def _unmatched_decided(  # noqa: PLR0913, PLR0917
        self,
        decide: Callable[[Any], object],
        key: Any,
        value: Any,
        key_error: Invalid | None,
        out: dict[Any, Any],
        errors: list[Invalid],
    ) -> None:
        """Handle an unmatched key the way the callable policy says for this key.

        The answer is applied exactly as the constant it names would be. An
        ``Invalid`` the callable raises is that key's error, reported at its path.
        """
        try:
            decision = _decided_policy(decide, key)
        except Invalid as exc:
            self._collect_key_error(key, exc, errors)
            return

        if decision == ALLOW_EXTRA:
            out[key] = value
        elif decision != REMOVE_EXTRA:
            self._reject_unmatched(key, key_error, errors)

    def _reject_unmatched(
        self, key: Any, key_error: Invalid | None, errors: list[Invalid]
    ) -> None:
        """Report an unmatched key under ``PREVENT_EXTRA``.

        A wildcard key validator's own rejection wins; without one, it is the
        generic extra-key error.
        """
        if key_error is not None:
            self._collect_key_error(key, key_error, errors)
        else:
            errors.append(self._extra_key_error(key))

    @staticmethod
    def _collect_key_error(key: Any, exc: Invalid, errors: list[Invalid]) -> None:
        """Gather an error about ``key`` itself, prefixed with the key.

        A key validator like Any raises MultipleInvalid; its leaf errors are
        reported (keyed by this key), not the wrapper. Key failures are not
        tagged "dictionary value": they are about the key, not a value.
        """
        leaf = exc.errors if isinstance(exc, MultipleInvalid) else [exc]
        for error in leaf:
            error.prepend([key])
            errors.append(error)

    def _extra_key_error(self, key: Any) -> ExtraKeysInvalid:
        """Build the unmatched-key error, suggesting close schema keys when any.

        The offending key is never suggested back (``suggest_exclude``), so a key
        that failed only on its value (a Remove whose value did not validate) does
        not echo itself. Both the exclusion filter and the suggestion match are
        deferred to the error, so an unknown-key error raised in a discarded
        combinator branch never pays for the pool copy or difflib.
        """
        return ExtraKeysInvalid(
            path=[key],
            suggest_value=key,
            suggest_pool=self._key_names,
            suggest_exclude=key,
            translation_key="not_a_valid_option",
        )

    def _finalize(
        self,
        out: dict[Any, Any],
        errors: list[Invalid],
        seen: bytearray,
    ) -> None:
        """Apply defaults for absent keys and flag missing required keys."""
        for index, candidate in self._finalizers:
            if seen[index]:
                continue

            marker = candidate.default_marker
            factory = UNDEFINED if marker is None else marker.default
            if not isinstance(factory, Undefined):
                default = factory()
                if not isinstance(default, Undefined):
                    # The default is validated through the value schema, the way
                    # voluptuous does: a default is coerced (``default="1"``
                    # through ``Coerce(int)`` yields ``1``) and a default that
                    # fails its schema is reported, not stored raw.
                    self._store(
                        candidate.key_schema,
                        default,
                        candidate.check_value,
                        out,
                        errors,
                    )
                    continue
                # A default callable may return ``UNDEFINED`` to decline at
                # validation time, meaning "no default this run". The key is then
                # treated as if it had no default: an Optional is left absent, a
                # Required still reports the missing key below.
                if not candidate.required:
                    continue
            elif not candidate.required:
                # An optional key with no default right now is simply left absent.
                continue

            if candidate.complex_keys is not None:
                # Required(Any("a", "b")): at least one of the listed keys must be
                # present (voluptuous 0.16.0). A custom marker msg still wins.
                errors.append(
                    RequiredFieldInvalid(
                        candidate.msg,
                        path=[candidate.key_schema],
                        translation_key="required_any_of",
                        placeholders={"keys": plain_strings(candidate.complex_keys)},
                    ),
                )
            else:
                # A finalizer reaching here is required and unfilled: it has no
                # default, or its default callable declined. A Required marker's
                # own ``msg`` wins, matching voluptuous.
                missing = RequiredFieldInvalid(
                    candidate.msg,
                    path=[candidate.key_schema],
                    translation_key="required",
                )
                missing._absent_key = True  # noqa: SLF001
                errors.append(missing)

    def _empty_exclusive_group(
        self,
        group: str,
        members: list[int],
        out: dict[Any, Any],
        errors: list[Invalid],
    ) -> None:
        """Handle an exclusive group with no key present: default in, or require one.

        A member's default fills the group (validated through its value schema,
        like any default), which satisfies the group, so it is tried first. With
        no default but a ``required`` member, an empty group is an error.
        """
        for index in members:
            candidate = self._candidates[index]
            marker = candidate.default_marker
            factory = UNDEFINED if marker is None else marker.default
            if not isinstance(factory, Undefined):
                default = factory()
                if not isinstance(default, Undefined):
                    self._store(
                        candidate.key_schema,
                        default,
                        candidate.check_value,
                        out,
                        errors,
                    )
                    return
                # This default declined. Try the next member, then the required
                # check below.

        if any(self._candidates[index].exclusive_required for index in members):
            keys = [self._candidates[index].key_schema for index in members]
            errors.append(
                RequiredFieldInvalid(
                    path=[VirtualPathComponent(plain_string(group))],
                    translation_key="required_one_of",
                    # The template names only the keys; the group rides along so
                    # a consumer of ``as_dict``, which drops the group segment
                    # from the path, still learns which group failed.
                    placeholders={
                        "keys": plain_strings(keys),
                        "group": plain_string(group),
                    },
                ),
            )

    def _group_msg(self, members: list[int]) -> str | None:
        """Return the first group member's custom message, if a marker set one."""
        for index in members:
            if self._candidates[index].msg is not None:
                return self._candidates[index].msg
        return None

    def _check_groups(
        self,
        out: dict[Any, Any],
        errors: list[Invalid],
        seen: bytearray,
    ) -> None:
        """Enforce the Exclusive (at most one) and Inclusive (all or none) groups."""
        for group, members in self._exclusive_groups:
            # A plain counting loop: a genexpr plus sum() would allocate a generator
            # and a frame per group on every validation of the mapping.
            present = 0
            for index in members:
                if seen[index]:
                    present += 1
            if present > 1:
                errors.append(
                    ExclusiveInvalid(
                        self._group_msg(members),
                        path=[VirtualPathComponent(plain_string(group))],
                        translation_key="exclusive_group",
                        placeholders={"group": plain_string(group)},
                    ),
                )
            elif present == 0:
                self._empty_exclusive_group(group, members, out, errors)
        for group, members in self._inclusive_groups:
            # Only the count matters (the missing keys are never named), so count
            # instead of building a list.
            missing = 0
            for index in members:
                if not seen[index]:
                    missing += 1
            if missing and missing != len(members):
                errors.append(
                    InclusiveInvalid(
                        self._group_msg(members),
                        path=[VirtualPathComponent(plain_string(group))],
                        translation_key="inclusive_group",
                        placeholders={"group": plain_string(group)},
                    ),
                )


def _iterate_object(obj: Any) -> Any:
    """Yield ``(name, value)`` for an object's attributes, ``__slots__`` included."""
    try:
        attributes = vars(obj)
    except TypeError:
        # A namedtuple (or similar) has no ``__dict__`` but exposes ``_asdict``.
        attributes = obj._asdict() if hasattr(obj, "_asdict") else {}
    yield from attributes.items()

    slots = getattr(obj, "__slots__", ())
    # A single slot may be declared as a plain string, which names one slot, not
    # one per character.
    if isinstance(slots, str):
        slots = (slots,)

    for key in slots:
        if key != "__dict__":
            yield (key, getattr(obj, key))


class _ObjectValidator:
    """Validate an object's attributes like a mapping, then rebuild the object."""

    def __init__(self, mapping: _MappingValidator, cls: Any) -> None:
        """Store the attribute validator and the optional required class."""
        self._mapping = mapping
        self._cls = cls

    def __call__(self, data: Any) -> Any:
        """Validate the attributes and reconstruct an object of the same type."""
        if self._cls is not UNDEFINED and not isinstance(data, self._cls):
            raise ObjectInvalid(
                translation_key="expected_object",
                placeholders={"cls": self._cls},
            )

        # voluptuous skips attributes that are None, so they fall to their schema
        # default (or are simply absent) rather than failing a typed value check.
        attributes = {
            name: value for name, value in _iterate_object(data) if value is not None
        }

        validated = self._mapping(attributes)
        return type(data)(**validated)


class _SequenceValidator:
    """Validate a sequence: every item must match one of the element schemas."""

    def __init__(
        self,
        base_type: Any,
        element_checks: list[CompiledSchema],
        remove_flags: list[bool],
        element_schemas: tuple[Any, ...],
    ) -> None:
        """Store the sequence category to match and the per-element validators.

        ``element_schemas`` is the declaration the checks were compiled from, as
        it was then. The code generator inlines from it, never from the schema's
        live attribute, so generated code checks what this engine checks.
        """
        self._base_type = base_type
        self._element_checks = element_checks
        self._remove_flags = remove_flags
        self._element_schemas = element_schemas
        # A Remove element drops matching items, so the fast single-element paths
        # (which always keep a match) are disabled when any element is a Remove.
        has_remove = any(remove_flags)
        # The common case is a single element schema (``[int]``, ``[str]``); keep
        # it on a tight loop that skips the multi-candidate matching machinery.
        self._single = (
            element_checks[0] if len(element_checks) == 1 and not has_remove else None
        )
        # A single plain type element (``[int]``) is the hottest case: inline the
        # isinstance so each item costs no function call at all.
        self._single_type = getattr(self._single, "checked_type", None)

    def __call__(self, data: Any) -> Any:  # noqa: PLR0912
        """Validate each item, rebuilding the sequence of the original type."""
        if not isinstance(data, self._base_type):
            raise SequenceTypeInvalid(
                translation_key="expected_sequence",
                placeholders={"expected": self._base_type.__name__},
            )

        result: list[Any] = []
        errors: list[Invalid] = []
        try:
            item_type = self._single_type

            if item_type is not None:
                # Inlined ``[<type>]``: isinstance per item, no per-item call.
                expected = item_type.__name__
                append = result.append
                for index, item in enumerate(data):
                    if isinstance(item, item_type):
                        append(item)
                    else:
                        errors.append(_type_error(expected, [index], None))
            elif (check := self._single) is not None:
                append = result.append
                for index, item in enumerate(data):
                    try:
                        append(check(item))
                    except Invalid as exc:
                        exc.prepend([index])
                        if isinstance(exc, MultipleInvalid):
                            errors.extend(exc.errors)
                        else:
                            errors.append(exc)
            else:
                for index, item in enumerate(data):
                    self._validate_item(index, item, result, errors)

            if errors:
                # A copy, so emptying the list below leaves ``args`` intact.
                raise MultipleInvalid(list(errors))

            # A plain list is the hot case: ``result`` is already a fresh list of the
            # validated items, so return it directly rather than copying it into a new
            # one. Other types are rebuilt as the data's own type (voluptuous semantics),
            # so a subclass or namedtuple round-trips. A namedtuple takes its fields
            # positionally, not a single iterable, so it is rebuilt with a splat. A
            # subclass whose constructor is not ``(iterable)`` cannot be rebuilt that
            # way, so fall back to the plain base type rather than leak its TypeError.
            out_type = type(data)
            if out_type is list:
                return result
            try:
                if issubclass(out_type, tuple) and hasattr(out_type, "_fields"):
                    return out_type(*result)
                return out_type(result)
            except TypeError:
                return list(result) if issubclass(out_type, list) else tuple(result)
        finally:
            # On every way out; see ``Invalid``.
            errors.clear()

    def _validate_item(
        self,
        index: int,
        item: Any,
        result: list[Any],
        errors: list[Invalid],
    ) -> None:
        """Match an item against the element schemas, recording any failure.

        An item must match one of the element schemas. When none match,
        voluptuous reports the *last* candidate's error (so ``[int, str]`` on a
        float reports "expected str"), keeping its message and subclass. An item
        matching a ``Remove`` element is dropped instead of appended.
        """
        last_error: Invalid | None = None
        try:
            for check, is_remove in zip(
                self._element_checks, self._remove_flags, strict=True
            ):
                try:
                    validated = check(item)
                except Invalid as exc:
                    last_error = exc
                else:
                    if not is_remove:
                        result.append(validated)
                    return

            if last_error is None:
                # No element schemas at all: nothing can match this item.
                errors.append(Invalid(path=[index], translation_key="invalid_value"))
                return

            last_error.prepend([index])
            if isinstance(last_error, MultipleInvalid):
                errors.extend(last_error.errors)
            else:
                errors.append(last_error)
        finally:
            # A rejected element check leaves its error here; see ``Invalid``.
            del last_error
