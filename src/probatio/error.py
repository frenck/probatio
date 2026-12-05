"""Errors raised by probatio when validation fails.

The hierarchy mirrors voluptuous so existing error handling keeps working: a
single ``Invalid`` base, an aggregating ``MultipleInvalid``, and a set of
semantic subclasses that callers catch by type.

Every error carries two layers. The voluptuous-compatible layer is ``path`` (a
list of segments), ``msg``, ``error_message`` (the bare message, without the
path), and ``error_type``; downstream code reads these attributes, so they keep
their voluptuous semantics. The structured layer is additive: a stable
machine-readable ``code`` (defaulted per error class), a ``context`` dict, and
``translation_key`` / ``placeholders``, the message's catalog key and the raw
values it interpolates (see ``probatio._messages``). The built-in validators
fill all four; a caller raising its own error can too. Everything is surfaced
together by ``as_dict()``.

``str(error)`` is for humans and deliberately deviates from voluptuous
(ADR-015): the path renders as a dotted trail (``at 'hosts[2].name'``) instead
of ``@ data['hosts'][2]['name']``, and the ``error_type`` clause is not
rendered. Programmatic consumers read ``path``, ``code``, and ``as_dict()``;
the rendered string promises readability, not stability.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any, cast

from probatio._messages import render

# A single rendered path segment is capped at this length, so an error string
# cannot be blown up by a huge attacker-controlled mapping key. Far longer than
# any real key, so normal output is untouched.
_MAX_PATH_SEGMENT_LENGTH = 500


def _format_candidates(names: list[str]) -> str:
    """Render close-match names: ``'a'``, ``'a' or 'b'``, ``'a', 'b' or 'c'``."""
    quoted = [repr(name) for name in names]
    if len(quoted) == 1:
        return quoted[0]
    return f"{', '.join(quoted[:-1])} or {quoted[-1]}"


@dataclass(frozen=True)
class Location:
    """A source location for a value: its line, column, and file when known.

    Produced by a *locator*: a callable you supply that maps an error's ``path``
    back to where the offending value sits in the source (a location-aware loader
    is the usual source). ``humanize_error`` appends ``str(...)`` of it;
    programmatic callers read the fields directly. Line and column are 1-indexed;
    ``file`` is the source file or ``None`` when the source was not a file.
    """

    line: int
    column: int
    file: str | None = None

    def __str__(self) -> str:
        """Render as ``file:line:column`` (or ``line:column`` without a file)."""
        where = f"{self.file}:" if self.file else ""
        return f"{where}{self.line}:{self.column}"


def _render_segment(segment: Any) -> str:
    """Render one path segment, truncating an unreasonably long repr."""
    text = repr(segment)
    if len(text) > _MAX_PATH_SEGMENT_LENGTH:
        return text[: _MAX_PATH_SEGMENT_LENGTH - 3] + "..."
    return text


# A mapping key that reads cleanly bare in a dotted path: identifier-like,
# hyphens allowed (common in configuration keys).
_BARE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*\Z")


def render_path(path: list[Any]) -> str:
    """Render an error path as a dotted trail: ``server.port``, ``hosts[2].name``.

    This is the rendering ``str(error)`` uses; it is public so a consumer
    building its own error output renders paths the same way. Mapping keys join
    with dots, integer segments (list indices, integer keys) render as ``[n]``,
    and anything else (a key with spaces, a marker object) falls back to its
    bracketed ``repr``. Group segments keep their ``<group>`` rendering (see
    ``VirtualPathComponent``), for identifier-like group names only: path
    segments can be attacker-controlled mapping keys, and ``repr`` in the
    fallback is what keeps control characters out of the rendered string. An
    empty path renders as an empty string.
    """
    parts: list[str] = []
    for segment in path:
        if isinstance(segment, str):
            # str(...) honors subclasses like VirtualPathComponent (``<group>``).
            text = str(segment)
            if len(text) <= _MAX_PATH_SEGMENT_LENGTH and (
                _BARE_KEY.fullmatch(text)
                or (
                    text.startswith("<")
                    and text.endswith(">")
                    and _BARE_KEY.fullmatch(text[1:-1])
                )
            ):
                parts.append(f".{text}" if parts else text)
                continue
        elif isinstance(segment, int) and not isinstance(segment, bool):
            parts.append(f"[{segment}]")
            continue
        parts.append(f"[{_render_segment(segment)}]")
    return "".join(parts)


class Error(Exception):
    """Base class for all probatio errors."""


class SchemaError(Error):
    """The schema definition itself is invalid (a programming error)."""


class Invalid(Error):
    """The data did not match the schema."""

    # Reference cycles: a raised ``Invalid`` keeps its traceback, and the traceback
    # keeps every frame the error passed through, including the frame that caught
    # it. A frame that still holds the error (a ``last_error`` or ``best`` local, or
    # an ``errors`` list) when it returns or raises is therefore a cycle: frame,
    # error, traceback, frame. Everything else that frame references (the input
    # data, the half-built output) then stays alive until the cyclic collector
    # runs, and the collector counts objects, not bytes, so a ten-object cycle can
    # pin a large payload. It happens on successful validations too, whenever an
    # earlier branch was rejected.
    #
    # So the engine lets go of a caught error on the way out of its frame: a
    # ``finally`` deletes the local that holds the error, or empties the list of
    # errors. It covers the whole frame, because the frame can also be left early,
    # by an exception from a default factory or from user code. The list is
    # emptied, not just dropped, because the helper frames it was passed to still
    # reference it; and it is copied into the ``MultipleInvalid`` first, which
    # keeps what it was given as ``args[0]``.
    # Clearing ``__traceback__`` instead does not work, because a ``__cause__``
    # reaches the same frames through its own traceback. Code that catches an
    # ``Invalid`` and keeps it past the ``except`` block needs the same care;
    # ``tests/test_memory.py`` measures it.

    # Stable machine-readable code for this kind of error. Subclasses set it, so
    # every raise is coded without passing ``code`` at the call site. An explicit
    # ``code`` argument still wins.
    default_code: str | None = None

    # Class-level defaults for the rarely-passed fields, stored on the instance
    # only when a non-default value is given. Error construction is a hot path in
    # its own right (an ``Any`` miss builds an error per branch and discards most),
    # and a store skipped is a store saved. The setters below still write through
    # to the instance, shadowing the class default, so mutation works unchanged.
    # ``_path`` stays per-instance: it is exposed as a mutable list.
    _error_type: str | None = None
    _secret = False
    _code: str | None = None
    _context: dict[str, Any] | None = None
    _translation_key: str | None = None
    _placeholders: dict[str, Any] | None = None

    def __init__(
        self,
        message: str | None = None,
        path: list[Any] | None = None,
        error_message: str | None = None,
        error_type: str | None = None,
        *,
        code: str | None = None,
        context: dict[str, Any] | None = None,
        translation_key: str | None = None,
        placeholders: dict[str, Any] | None = None,
    ) -> None:
        """Create an error for ``message`` at the given ``path``.

        With ``message`` omitted and a ``translation_key`` given, the message
        text is rendered from the English catalog on first read (and cached),
        so an error that is built and discarded never pays for formatting.
        An explicit ``message`` always wins; the key still rides along for a
        consumer rendering its own output.

        The error takes ownership of ``context`` and ``placeholders``: pass a
        fresh dict, not one you keep mutating. Error construction sits on the
        engine's reject path, and skipping a defensive copy there is a measured
        win; every built-in raise site passes a fresh literal.
        """
        # A deferred error still carries one args entry (``None``): a raise-and-
        # discard loop with empty-args exceptions segfaults CPython 3.13 under
        # CodSpeed's native walltime hooks (reproduced ~50% of runs on the
        # any-miss benchmark; clean without instrumentation). ``None`` is the
        # "render me lazily" marker that ``_message_text`` replaces.
        super().__init__(message)

        self._path = list(path) if path else []
        self._error_message = error_message or message
        if error_type is not None:
            self._error_type = error_type
        if code is not None:
            self._code = code
        # Owned, not copied (see the docstring): the built-in raise sites all
        # pass fresh dict literals, and the reject path is hot.
        if context:
            self._context = context
        if translation_key is not None:
            self._translation_key = translation_key
        if placeholders:
            self._placeholders = placeholders

    def _message_text(self) -> str:
        """Return the message text, rendering from the catalog on first read.

        An eagerly-messaged error carries its text in ``args``; a deferred one
        (``args[0] is None``) renders its ``translation_key`` template once and
        caches the result in ``args``, so later reads (and pickling) see a
        plain string.
        """
        text = self.args[0]
        if text is not None:
            return cast("str", text)
        rendered = (
            render(self._translation_key, self._placeholders)
            if self._translation_key is not None
            else ""
        )
        self.args = (rendered,)
        return rendered

    @property
    def msg(self) -> str:
        """The human-readable message."""
        return self._message_text()

    @property
    def path(self) -> list[Any]:
        """The path of keys and indices to the offending value."""
        return self._path

    @property
    def error_message(self) -> str:
        """The bare message, without the path appended."""
        if self._error_message is not None:
            return self._error_message
        return self._message_text()

    @property
    def error_type(self) -> str | None:
        """The kind of value that failed, for example ``dictionary value``."""
        return self._error_type

    @error_type.setter
    def error_type(self, value: str | None) -> None:
        """Set the kind of value that failed (voluptuous sets this while compiling)."""
        self._error_type = value

    @property
    def secret(self) -> bool:
        """Whether the offending value must be redacted, not echoed, when rendered.

        Set by the mapping engine for an error under a ``Secret`` key. Setting it
        scrubs the error: the message becomes the generic ``not a valid value``
        (``translation_key`` ``not_a_valid_value``), ``placeholders`` and
        ``context`` empty, and the chained ``__cause__`` and ``__context__`` are
        dropped (along with any ``add_note`` notes), because any of them can quote
        the value. ``code``, ``path``, and ``error_type`` stay, so a caller still
        learns which field failed and how.
        ``humanize_error`` shows ``<redacted>`` instead of the value.

        Redaction is one-way: setting the flag back to ``False`` only clears the
        flag, the scrubbed message does not come back.
        """
        return self._secret

    @secret.setter
    def secret(self, value: bool) -> None:
        """Mark the offending value for redaction (scrubbing the error), or unmark it."""
        if value:
            self._redact()
        self._secret = value

    def _redact(self) -> None:
        """Scrub everything that can quote the offending value.

        Done once, when the error is marked, so every way of reading it (``str``,
        ``repr``, ``args``, pickling, ``as_dict``) is covered without a per-read
        check. The message goes back to deferred (``args == (None,)``, never empty;
        see ``__init__``) and renders the generic catalog sentence.
        """
        self.args = (None,)
        self._error_message = None
        self._translation_key = "not_a_valid_value"
        self._placeholders = None
        self._context = None

        self._drop_attachments()

    def _drop_attachments(self) -> None:
        """Drop what rides along with the error and is printed with it.

        A chained exception's own message can quote the value (``int("s3cr3t")``
        says so), and so can a note added with ``add_note``; a logged traceback
        prints both, and a pickle carries the notes.
        """
        self.__cause__ = None
        self.__context__ = None
        self.__suppress_context__ = True
        if hasattr(self, "__notes__"):
            del self.__notes__

    @property
    def code(self) -> str | None:
        """The stable machine-readable code (the class default unless overridden)."""
        return self._code if self._code is not None else type(self).default_code

    @property
    def context(self) -> dict[str, Any]:
        """Structured detail about the failure (for example the expected type)."""
        if self._context is None:
            self._context = {}
        return self._context

    @property
    def translation_key(self) -> str | None:
        """An optional key for localizing the message."""
        return self._translation_key

    @property
    def placeholders(self) -> dict[str, Any]:
        """Values to interpolate into the translated message."""
        if self._placeholders is None:
            self._placeholders = {}
        return self._placeholders

    def __str__(self) -> str:
        """Render the message with the path to the offending value appended."""
        output = self._message_text()

        if self._path:
            output += f" at '{render_path(self._path)}'"

        return output

    def __repr__(self) -> str:
        """Render like an eager exception: a deferred message renders first.

        Without this, ``repr`` of a not-yet-read deferred error would leak the
        ``None`` sentinel (``ScalarInvalid(None)``); rendering first keeps the
        repr identical to an eagerly-messaged error.
        """
        self._message_text()
        return super().__repr__()

    def prepend(self, path: list[Any]) -> None:
        """Grow the path from the front, as the error bubbles up the schema."""
        self._path = [*path, *self._path]

    def as_dict(self) -> dict[str, Any]:
        """Render the error as a structured, serializable dictionary."""
        return {
            "code": self.code,
            "message": self.error_message,
            "path": list(self.path),
            "secret": self.secret,
            "context": dict(self.context),
            "translation_key": self.translation_key,
            "placeholders": dict(self.placeholders),
        }


# How close a candidate must be before it is offered as "did you mean ...?".
# difflib defaults to 0.6, which is too loose for identifier-shaped names: two keys
# that share a prefix and nothing else clear it on the prefix alone (``device_class``
# against ``device_info`` scores 0.609, and their distinguishing halves have not one
# character in common). A wrong hint is worse than no hint, because it sends the
# reader after the wrong field.
#
# The bill is paid by the short names. One edit in a four-letter key still scores
# 0.75 ("nmae" for "name") and is hinted; one in a three-letter value scores 0.667
# ("rid" for "red") and is not. That is the right way round. At that length nothing
# separates a typo from a different word, and the short name is readable in the
# error as it stands. The value pools pay least of all: an ``In`` or enum error
# already lists every allowed value, so the hint there decorates an answer the
# reader can already see, where an unknown key has only the hint to go on.
_SUGGESTION_CUTOFF = 0.7

# The longest value a hint is matched for. Keys and option values are identifiers,
# a few dozen characters at most, so a longer value is not a typo of one. difflib
# pays for the value's length (a 1,000,000 character key took 150 to 300 ms to
# hint), so the value an attacker controls is capped. The pool needs no cap of its
# own: an entry more than about 1.86 times the value's length cannot reach the
# cutoff, and difflib rejects it on the two lengths alone, without comparing.
_SUGGESTION_MAX_LENGTH = 200

# The largest pool a hint is matched against. A typo-shaped value costs about two
# microseconds per entry, so a pool this size costs about 2 ms per hinted error.
# Real option sets stay well under it (the IANA time zones are about 600), and an
# ``In`` this large already lists every allowed value in its message.
_SUGGESTION_MAX_POOL = 1000

# How many errors of one validation get a hint. Each hint is a match against the
# whole pool, so a payload with many unknown keys multiplies the cost: 10,000 of
# them against a 500-key schema took 17 seconds to render. Past this many, the
# reader faces a wall of errors rather than a typo. Twenty hints against a
# 20-key schema render in about 1 ms, and against the largest pool in about 40 ms.
_SUGGESTION_MAX_HINTED = 20

_NO_SUGGESTION = object()


class _SuggestionInvalid(Invalid):
    """An ``Invalid`` that suggests close allowed values, matched only when read.

    The match against the allowed string ``suggest_pool`` (``difflib``, which is
    not cheap) is deferred until the error's ``candidates`` or message is actually
    read. An error raised speculatively inside a combinator and then discarded
    never pays for it; a surfaced error pays exactly once and caches the result.
    The "``, did you mean ...?``" suffix is appended to the default message only
    (a custom ``msg`` still records candidates but keeps its own text).

    The value is untrusted input, so the match never runs its code: only a
    ``str`` (or subclass) is matched, read through ``str``'s own methods, and
    the value is kept only while a hint can still use it. Past the limits above
    (value length, pool size, hints per validation) ``candidates`` is empty, as
    when nothing was close.
    """

    # Class-level defaults, as on ``Invalid``: an error that cannot hint (and every
    # error before its first read) skips these stores, and the stores skipped pay
    # for the value checks in ``__init__`` on the reject path.
    _suggest_value: Any = _NO_SUGGESTION
    _suggest_pool: tuple[str, ...] | list[str] = ()
    _suggest_exclude: Any = _NO_SUGGESTION
    _with_suffix = True
    _candidates: list[str] | None = None
    _suffix_cache: str | None = None

    def __init__(
        self,
        message: str | None = None,
        path: list[Any] | None = None,
        error_message: str | None = None,
        error_type: str | None = None,
        *,
        suggest_value: Any = _NO_SUGGESTION,
        suggest_pool: tuple[str, ...] | list[str] = (),
        suggest_exclude: Any = _NO_SUGGESTION,
        suffix: bool = True,
        code: str | None = None,
        context: dict[str, Any] | None = None,
        translation_key: str | None = None,
        placeholders: dict[str, Any] | None = None,
    ) -> None:
        """Record what to match against; the match itself happens lazily.

        ``suggest_exclude`` names one pool entry to leave out of the match (an
        unknown key must not suggest itself back); it is applied lazily with the
        match, so the raiser can pass its prebuilt pool without copying it.
        """
        # Keep the value only when a hint can use it, so an error that outlives
        # the payload does not pin a large input. The value is read through
        # ``type()`` and ``str.__len__`` only, never through a method a subclass
        # can override; a plain ``str`` takes the cheaper ``len``.
        value_type = type(suggest_value)
        if value_type is str:
            hintable = len(suggest_value) <= _SUGGESTION_MAX_LENGTH
        else:
            hintable = (
                issubclass(value_type, str)
                and str.__len__(suggest_value) <= _SUGGESTION_MAX_LENGTH
            )
        if hintable and 0 < len(suggest_pool) <= _SUGGESTION_MAX_POOL:
            self._suggest_value = suggest_value
            self._suggest_pool = suggest_pool
            self._suggest_exclude = suggest_exclude
        if not suffix:
            self._with_suffix = False

        super().__init__(
            message,
            path,
            error_message,
            error_type,
            code=code,
            context=context,
            translation_key=translation_key,
            placeholders=placeholders,
        )

    @property
    def candidates(self) -> list[str]:
        """The close matches among the allowed values, computed on first read."""
        cached = self._candidates
        if cached is not None:
            return cached

        matches = self._match()

        # A concurrent read may have matched first and released the value, which
        # leaves this read with an empty match; its result wins.
        cached = self._candidates
        if cached is not None:
            return cached

        self._candidates = matches
        self._release_suggestion()
        return matches

    def _match(self) -> list[str]:
        """Match the value against the pool, on plain ``str`` copies only.

        ``str.__str__`` copies a subclass's characters without calling its own
        methods, so neither the value nor a pool entry runs code here, and the
        comparison and hashing difflib does are all ``str``'s.
        """
        # Asked by type, not by identity with the sentinel: a copied or unpickled
        # error holds a different sentinel object. The pool is the caller's list
        # and may have grown since the error was built, so its size is asked again.
        value = self._suggest_value
        if (
            not issubclass(type(value), str)
            or len(self._suggest_pool) > _SUGGESTION_MAX_POOL
        ):
            return []

        # An entry more than twice as long as the value cannot reach the cutoff
        # (difflib's own length bound is 2 * shorter / total), so it is left out
        # before it is copied: a long entry then costs neither the copy nor a look.
        longest = 2 * str.__len__(value)
        exclude = self._suggest_exclude
        plain_exclude = str.__str__(exclude) if issubclass(type(exclude), str) else None
        pool = [
            str.__str__(name)
            for name in self._suggest_pool
            if issubclass(type(name), str) and str.__len__(name) <= longest
        ]
        if plain_exclude is not None:
            pool = [name for name in pool if name != plain_exclude]

        return get_close_matches(str.__str__(value), pool, cutoff=_SUGGESTION_CUTOFF)

    def _release_suggestion(self) -> None:
        """Drop the value and its pool; no hint will be matched from them again."""
        self._suggest_value = _NO_SUGGESTION
        self._suggest_pool = ()
        self._suggest_exclude = _NO_SUGGESTION

    def _suppress_hint(self) -> None:
        """Settle on no hint without matching, for an error past the cap.

        The empty result is cached, so the error stays settled when it is copied
        or pickled, where a released value alone would not survive as such.
        """
        self._candidates = []
        self._release_suggestion()

    def _redact(self) -> None:
        """Scrub the error and settle on no hint, dropping any already matched.

        A hint names an allowed value one typo away from the secret, so it gives
        the secret away as surely as the value itself. It may already have been
        read and cached, so the cached suffix goes too.
        """
        super()._redact()
        self._suppress_hint()
        self._suffix_cache = None

    def _may_hint(self) -> bool:
        """Whether this error has, or could still compute, a hint."""
        if self._candidates is None:
            return issubclass(type(self._suggest_value), str)
        return bool(self._candidates)

    def _suffix_text(self) -> str:
        """Return the ``, did you mean ...?`` fragment for the message, cached.

        The fragment renders from the catalog (``did_you_mean``), so it is
        addressable by key like the base sentences.
        """
        if self._suffix_cache is None:
            self._suffix_cache = (
                render(
                    "did_you_mean",
                    {"candidates": _format_candidates(self.candidates)},
                )
                if self._with_suffix and self.candidates
                else ""
            )
        return self._suffix_cache

    @property
    def error_message(self) -> str:
        """The bare message, with the suggestion suffix when there is one."""
        base = (
            self._error_message
            if self._error_message is not None
            else self._message_text()
        )
        return base + self._suffix_text()

    @property
    def msg(self) -> str:
        """The human-readable message (same text as ``error_message`` here)."""
        return self.error_message

    @property
    def context(self) -> dict[str, Any]:
        """Structured detail, including the close matches when there are any."""
        ctx = dict(self._context) if self._context else {}
        if self.candidates:
            ctx.setdefault("candidates", self.candidates)
        return ctx

    def __str__(self) -> str:
        """Render the (suffixed) message with the path to the offending value."""
        output = self.error_message

        if self._path:
            output += f" at '{render_path(self._path)}'"

        return output


def _limit_hints(errors: list[Invalid], hinted: int = 0) -> int:
    """Keep the hint on the first few errors that can carry one, drop the rest.

    The count lives in this call, on errors this validation just built, so a
    schema used from several threads shares nothing. A hint already computed is
    left alone (it was paid for and may have been read), and it counts. A
    collection among the errors (a validator of the caller's own can nest one)
    spends from the same budget. Returns how many errors could carry a hint,
    counting on from ``hinted``.
    """
    for error in errors:
        if isinstance(error, MultipleInvalid):
            hinted = _limit_hints(error.errors, hinted)
        elif isinstance(error, _SuggestionInvalid) and error._may_hint():  # noqa: SLF001
            hinted += 1
            if hinted > _SUGGESTION_MAX_HINTED and error._candidates is None:  # noqa: SLF001
                error._suppress_hint()  # noqa: SLF001

    return hinted


def settle_hints(errors: list[Invalid]) -> None:
    """Settle every error that has not matched a hint yet on having none.

    For a caller that renders messages while it validates. A hint is matched
    when a message is first read, which is a cost the reader of an error
    chooses to pay; rendering during validation would charge it for every
    failing value of a payload, before anyone asked for a message.
    """
    for error in errors:
        if isinstance(error, MultipleInvalid):
            settle_hints(error.errors)
        elif isinstance(error, _SuggestionInvalid) and error._candidates is None:  # noqa: SLF001
            error._suppress_hint()  # noqa: SLF001


class MultipleInvalid(Invalid):
    """A collection of validation errors gathered from one validation pass."""

    # How many collected errors could carry a hint, once that has been counted.
    # A class-level default, so the common small collection stores nothing.
    _hinted: int | None = None

    def __init__(self, errors: list[Invalid] | None = None) -> None:
        """Wrap the given child errors (a shallow copy is kept)."""
        copied: list[Invalid] = list(errors) if errors else []
        self.errors = copied

        # The engines flatten every collected error into the outermost collection,
        # so capping here caps the whole validation. Only a collection longer than
        # the cap can exceed it, which keeps the common small one at a length check.
        # A few collections nested by hand are each capped on their own: looking
        # for them here would cost every small collection a third of its build.
        if len(copied) > _SUGGESTION_MAX_HINTED:
            self._hinted = _limit_hints(copied)

    def __repr__(self) -> str:
        """Show the wrapped errors."""
        return f"MultipleInvalid({self.errors!r})"

    @property
    def msg(self) -> str:
        """The first error's message (empty when the collection is empty)."""
        return self.errors[0].msg if self.errors else ""

    @property
    def path(self) -> list[Any]:
        """The first error's path (empty when the collection is empty)."""
        return self.errors[0].path if self.errors else []

    @property
    def error_message(self) -> str:
        """The first error's bare message (empty when the collection is empty)."""
        return self.errors[0].error_message if self.errors else ""

    @property
    def error_type(self) -> str | None:
        """The first error's type (None when the collection is empty)."""
        return self.errors[0].error_type if self.errors else None

    @error_type.setter
    def error_type(self, value: str | None) -> None:
        """Set the first error's type (kept read-write to match the base class)."""
        if self.errors:
            self.errors[0].error_type = value

    @property
    def secret(self) -> bool:
        """Whether the first error is redacted (False when the collection is empty)."""
        return self.errors[0].secret if self.errors else False

    @secret.setter
    def secret(self, value: bool) -> None:
        """Set the redaction flag on every wrapped error, redacting them all.

        Every error, not only the first: the collection renders all of them
        (``repr``, ``as_dict``, ``humanize_error``), so marking only the one the
        getter reads would leave the rest quoting the value. A nested collection
        passes the flag on to its own errors.
        """
        for error in self.errors:
            error.secret = value

        if value:
            # ``args`` still holds the list the collection was built from, which
            # a pickle carries and which may have gained errors since.
            self.args = (self.errors,)
            self._drop_attachments()

    @property
    def code(self) -> str | None:
        """The first error's code (None when the collection is empty)."""
        return self.errors[0].code if self.errors else None

    @property
    def context(self) -> dict[str, Any]:
        """The first error's context (empty when the collection is empty)."""
        return self.errors[0].context if self.errors else {}

    @property
    def translation_key(self) -> str | None:
        """The first error's translation key (None when the collection is empty)."""
        return self.errors[0].translation_key if self.errors else None

    @property
    def placeholders(self) -> dict[str, Any]:
        """The first error's placeholders (empty when the collection is empty)."""
        return self.errors[0].placeholders if self.errors else {}

    def add(self, error: Invalid) -> None:
        """Append another error to the collection."""
        self.errors.append(error)

        # A collection built up one error at a time is capped like one built at
        # once. Only an error that could carry a hint is of interest, and the
        # errors already here are counted once, on the first such error.
        nested = isinstance(error, MultipleInvalid)
        if not nested and not (
            isinstance(error, _SuggestionInvalid) and error._may_hint()  # noqa: SLF001
        ):
            return

        hinted = self._hinted
        if hinted is None:
            self._hinted = _limit_hints(self.errors)
        else:
            self._hinted = _limit_hints([error], hinted)

    def prepend(self, path: list[Any]) -> None:
        """Prepend the path segments to every wrapped error."""
        for error in self.errors:
            error.prepend(path)

    def __str__(self) -> str:
        """Render the first error (a clear note when the collection is empty)."""
        return str(self.errors[0]) if self.errors else "no validation errors"

    def as_dict(self) -> dict[str, Any]:
        """Render every wrapped error as a structured dictionary."""
        return {"errors": [error.as_dict() for error in self.errors]}


class RequiredFieldInvalid(Invalid):
    """A required key was missing from the data."""

    default_code = "required"

    # Set by the mapping engine on the error it builds for a key that is absent,
    # so redaction can tell it from one a value validator raises (``AtLeastOne``
    # raises this class about a value that is there).
    _absent_key = False


class ObjectInvalid(Invalid):
    """The value is not the expected object."""

    default_code = "object"


class DictInvalid(Invalid):
    """The value is not a mapping."""

    default_code = "not_a_dictionary"


class ExtraKeysInvalid(_SuggestionInvalid):
    """A mapping key matched no schema key under ``PREVENT_EXTRA``.

    Carries ``candidates``: the close matches among the schema's known keys, so a
    caller can render (or has already rendered) a "did you mean ...?" hint. The
    match is lazy (see ``_SuggestionInvalid``) and empty when nothing was close.
    """

    default_code = "extra_keys_not_allowed"


class ExclusiveInvalid(Invalid):
    """More than one key from a mutually exclusive group was provided."""

    default_code = "exclusive"


class InclusiveInvalid(Invalid):
    """Some, but not all, keys from a co-dependent group were provided."""

    default_code = "inclusive"


class SequenceTypeInvalid(Invalid):
    """The value is not the expected sequence type (list, tuple, or set)."""

    default_code = "not_a_sequence"


class TypeInvalid(Invalid):
    """The value is not of the expected type."""

    default_code = "type"


class ValueInvalid(Invalid):
    """A validator rejected the value."""

    default_code = "value"


class ScalarInvalid(Invalid):
    """The value does not match a scalar literal."""

    default_code = "not_valid"


class CoerceInvalid(_SuggestionInvalid):
    """A value could not be coerced to the requested type.

    Carries ``candidates``: when the target is an ``Enum`` with string values, the
    close matches among them, so a caller can render (or has already rendered) a
    "did you mean ...?" hint. The match is lazy (see ``_SuggestionInvalid``) and
    empty for any other coercion.
    """

    default_code = "coerce"


class EnumInvalid(Invalid):
    """The value is not a member of the expected Enum, nor one of its values."""

    default_code = "enum"


class ImmutableInvalid(Invalid):
    """A field that may not change (immutable or write-once) was changed."""

    default_code = "immutable"


class AnyInvalid(Invalid):
    """The value matched none of the candidates."""

    default_code = "no_match"


class AllInvalid(Invalid):
    """The value failed one of a chain of validators."""

    default_code = "all"


class MatchInvalid(Invalid):
    """The value does not match the expected pattern."""

    default_code = "match"


class RangeInvalid(Invalid):
    """The value falls outside the allowed range."""

    default_code = "range"


class LengthInvalid(Invalid):
    """The value's length falls outside the allowed bounds."""

    default_code = "length"


class InInvalid(_SuggestionInvalid):
    """The value is not a member of the allowed set.

    Carries ``candidates``: the close matches among the allowed string members, so
    a caller can render (or has already rendered) a "did you mean ...?" hint. The
    match is lazy (see ``_SuggestionInvalid``) and empty when nothing was close
    enough or the members are not strings.
    """

    default_code = "not_in_list"


class NotInInvalid(Invalid):
    """The value is a member of a disallowed set."""

    default_code = "in_list"


class ContainsInvalid(Invalid):
    """The collection does not contain the required element."""

    default_code = "contains"


class ExactSequenceInvalid(Invalid):
    """The sequence does not match the expected exact sequence."""

    default_code = "exact_sequence"


class TrueInvalid(Invalid):
    """The value is not truthy."""

    default_code = "not_true"


class FalseInvalid(Invalid):
    """The value is not falsy."""

    default_code = "not_false"


class BooleanInvalid(Invalid):
    """The value could not be read as a boolean."""

    default_code = "boolean"


class UrlInvalid(Invalid):
    """The value is not a valid URL."""

    default_code = "url"


class EmailInvalid(Invalid):
    """The value is not a valid email address."""

    default_code = "email"


class DirInvalid(Invalid):
    """The value is not an existing directory."""

    default_code = "not_a_directory"


class LiteralInvalid(Invalid):
    """The value does not match a ``Literal``."""

    default_code = "not_valid"


class FileInvalid(Invalid):
    """The value is not an existing file."""

    default_code = "not_a_file"


class PathInvalid(Invalid):
    """The value is not an existing path."""

    default_code = "not_a_path"


class SymlinkInvalid(Invalid):
    """The value is not an existing symbolic link."""

    default_code = "not_a_symlink"


class SocketInvalid(Invalid):
    """The value is not an existing socket."""

    default_code = "not_a_socket"


class FifoInvalid(Invalid):
    """The value is not an existing named pipe (FIFO)."""

    default_code = "not_a_fifo"


class BlockDeviceInvalid(Invalid):
    """The value is not an existing block device."""

    default_code = "not_a_block_device"


class NotEnoughValid(Invalid):
    """Too few of a ``SomeOf`` group's validators passed."""

    default_code = "not_enough_valid"


class TooManyValid(Invalid):
    """Too many of a ``SomeOf`` group's validators passed."""

    default_code = "too_many_valid"


class DatetimeInvalid(Invalid):
    """The value is not a valid datetime."""

    default_code = "datetime"


class DateInvalid(Invalid):
    """The value is not a valid date."""

    default_code = "date"


class TimeInvalid(Invalid):
    """The value is not a valid time of day."""

    default_code = "time"


class DurationInvalid(Invalid):
    """The value is not a valid duration."""

    default_code = "duration"


class TimeZoneInvalid(Invalid):
    """The value is not a valid IANA time zone."""

    default_code = "time_zone"


class EpochInvalid(Invalid):
    """The value is not a valid Unix epoch timestamp."""

    default_code = "epoch"


class IpInvalid(Invalid):
    """The value is not a valid IP address or network."""

    default_code = "ip"


class MacAddressInvalid(Invalid):
    """The value is not a valid MAC address."""

    default_code = "mac_address"


class UuidInvalid(Invalid):
    """The value is not a valid UUID."""

    default_code = "uuid"


class HostnameInvalid(Invalid):
    """The value is not a valid hostname."""

    default_code = "hostname"


class SlugInvalid(Invalid):
    """The value is not a valid slug."""

    default_code = "slug"


class MultipleOfInvalid(Invalid):
    """The value is not a multiple of the required factor."""

    default_code = "multiple_of"


class JsonInvalid(Invalid):
    """The value is not a valid JSON string."""

    default_code = "json"
