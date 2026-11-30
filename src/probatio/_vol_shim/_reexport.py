"""Re-export a chosen slice of probatio's surface into a voluptuous-shaped module.

Each shim module passes the set of names voluptuous exposes for it (from
``_surface``), so the shim resolves voluptuous's names to probatio and nothing
more: a probatio-only validator, marker, or error cannot be imported through the
``voluptuous`` name.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import probatio

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


def reexport(namespace: dict[str, object], names: Iterable[str]) -> None:
    """Copy the named probatio objects into ``namespace`` and set its ``__all__``.

    A name probatio resolves on first access (``__version__`` reads the installed
    package metadata) stays lazy here too: copying it would pay that lookup on
    every ``install_as_voluptuous()``, whether anything reads the version or not.
    """
    selected = list(names)
    resolved = vars(probatio)
    deferred = frozenset(name for name in selected if name not in resolved)

    for name in selected:
        if name not in deferred:
            namespace[name] = resolved[name]

    if deferred:
        namespace["__getattr__"] = _resolve_on_access(
            str(namespace["__name__"]), deferred
        )
    namespace["__all__"] = selected


def _resolve_on_access(
    module_name: str, deferred: frozenset[str]
) -> Callable[[str], object]:
    """Build a module ``__getattr__`` that resolves the deferred names from probatio."""

    def __getattr__(name: str) -> object:  # noqa: N807 - the PEP 562 module hook
        """Resolve a deferred name from probatio on first access."""
        if name not in deferred:
            message = f"module {module_name!r} has no attribute {name!r}"
            raise AttributeError(message)
        return getattr(probatio, name)

    return __getattr__
