# ADR-018: A `Schema` generic in its result, by annotation only

**Date**: 2026-12-04
**Status**: Accepted

**Context**: Calling a `Schema` returns `Any`. That follows from the design: a
schema is a value, not a type declaration, and its result depends on what that
value says at runtime (markers, defaults, `Coerce`, `Remove`, extra keys, any
callable). The typing reference page says so plainly.

`DataclassSchema[C]` and `TypedDictSchema[C]` did carry a result type, but each
through its own trick: a subclass of plain `Schema` with a `__call__` declared
under `TYPE_CHECKING` to narrow the return. They were not a `Schema` of anything
to a checker, so there was no single type for "a schema that produces a `C`". A
helper taking a schema as an argument had to pick one of the three kinds, or take
a plain `Schema` and lose the type.

**Options considered**:

1. **Leave it.** `Schema` stays non-generic and returns `Any`. Costs nothing, and
   leaves the gap: no common type for the three kinds, and no way to state a
   result type you already know without a `cast` at every call site.
2. **Infer the result from the constructor argument.** Overloads on
   `Schema.__init__` that map `Schema(int)` to `Schema[int]`, `Schema(str)` to
   `Schema[str]`, and so on.
3. **Generic by annotation only.** `Schema` is generic in its result, covariant,
   with a default of `Any`. Nothing is inferred; you opt in with `Schema[Config]`.

**Decision**: Option 3.

- `class Schema(Generic[ResultT_co])`, where `ResultT_co` is covariant and
  defaults to `Any` (PEP 696). A bare `Schema(...)` is a `Schema[Any]`, so every
  existing schema types exactly as before, and a bare `Schema` annotation still
  passes `mypy --strict` without a type argument.
- `Schema[Config](...)` or `schema: Schema[Config] = Schema(...)` types the call
  as returning a `Config`.
- `DataclassSchema[C]` and `TypedDictSchema[C]` derive from `Schema[C]`. Their
  `TYPE_CHECKING` narrowing shims are gone, since the base now carries the type,
  and one parameter type, `Schema[C]`, accepts all three kinds.
- `extend`, `compile`, and `infer` keep returning `Self`. A Schema subclass gets
  its own class back, which a correct program relies on. The price: `extend` on a
  `Schema[Config]` is still typed `Schema[Config]`, though the merge changed the
  shape. No checker can express "this class, with the argument reset to `Any`",
  so the honest return type for a plain schema would cost every subclass its
  type. Restating the promise after an `extend` is on the caller.

Covariant, because a schema is a producer: one promising a `bool` keeps a promise
of an `int`.

Inference (option 2) was rejected for buying little. It would only cover a bare
type, which is the least interesting schema; the common one is a dict with
markers, and no overload set describes what that produces. Even the bare types
are less clean than they look: `Schema(int)` returns a `bool` for `True`, and a
`Coerce`, an `All` chain, or a callable makes the result whatever runs last. A
type that is right for `Schema(int)` and silently `Any` for everything else
teaches readers to trust it where they should not.

**Mechanism**: Probatio supports Python 3.12 (ADR-006) and has no runtime
dependencies (ADR-005). `typing.TypeVar` takes a `default` only from 3.13, and
`typing_extensions` is not something Probatio may require. So the defaulted
`TypeVar` lives under `TYPE_CHECKING`, spelled with `typing_extensions`, which
every checker ships stubs for; nothing is imported at runtime.

The runtime does not get `typing.Generic` either. Checkers see
`Generic[ResultT_co]` as the base; at runtime a stand-in turns that base into
plain `object`, and `Schema.__class_getitem__` returns a `types.GenericAlias`, the way
`list[int]` works. `Generic` would have run its own `__init_subclass__` on every
Schema subclass, reading the new class through its metaclass (which may be the
caller's code, where the compile-hook check deliberately runs none), and joined
every Schema's MRO. With the alias, a plain Schema is built, subclassed, and
validated exactly as before, and `__call__` gains no frame.

**Consequences**:

- `Schema[Config]` on a dict schema is unchecked. Nothing compares the definition
  with `Config`; `Schema[Config]({"name": int})` type-checks and returns something
  that is not a `Config`. It is a promise like `typing.cast`, and the docs say so.
  `DataclassSchema` and `TypedDictSchema` remain the way to get a type derived
  rather than promised.
- Code that takes a schema can be typed `Schema[C]` and accept a derived schema
  or a promised one alike.
- `Schema[Config](...)` sets `__orig_class__` on the instance, as any generic
  alias call does. Validation, `repr`, and equality ignore it. Copying and
  pickling carry it along as ordinary instance state, the same as for any
  `Generic` class, so the type argument must be picklable too: a `Config`
  defined inside a function makes `pickle.dumps(Schema[Config](...))` fail where
  `Schema(...)` would not. Annotate the variable instead
  (`schema: Schema[Config] = Schema(...)`) when that matters; the annotation sets
  nothing on the instance.
- A subclass declared with its own type parameters, like `DataclassSchema[T]`,
  has `Generic` in its MRO through Python's PEP 695 class syntax. For those,
  `Schema.__class_getitem__` hands the subscription to `Generic`, so
  `DataclassSchema[C]` keeps counting its type arguments and substituting its
  parameters, as it did before.
- This is an addition, not a deviation: voluptuous has no typed `Schema`, and an
  unparameterized one behaves as it always did.
