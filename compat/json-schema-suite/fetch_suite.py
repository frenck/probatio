"""Fetch the official JSON-Schema-Test-Suite, at the commit this lane pins.

The suite is checked out with git into ``suite/`` next to this file, which is
git-ignored, not vendored. GitHub tarballs are not byte-stable, so there is no
archive checksum to pin. The commit id pins the content instead: git verifies
every object it fetches against it. Bumping the suite is an edit to ``COMMIT``
followed by a regenerate of ``expectations.json`` and a look at its diff.

A checkout that already sits, clean, at the pinned commit is left alone, so
repeated local runs do not hit the network.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

REPOSITORY = "https://github.com/json-schema-org/JSON-Schema-Test-Suite"
COMMIT = "e2a68a15cd490750fd6b95e604e4054d7d978d1f"
CHECKOUT = Path(__file__).parent / "suite"


def _git(*arguments: str) -> str:
    """Run git inside the checkout and return its output, raising on failure."""
    completed = subprocess.run(  # noqa: S603
        ["git", *arguments],  # noqa: S607
        cwd=CHECKOUT,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _is_pinned_and_clean() -> bool:
    """Whether the checkout exists, sits at the pinned commit, and is unmodified."""
    if not (CHECKOUT / ".git").is_dir():
        return False

    try:
        head = _git("rev-parse", "HEAD")
        changes = _git("status", "--porcelain")
    except subprocess.CalledProcessError:
        return False

    return head == COMMIT and not changes


def main() -> str | None:
    """Check the suite out at the pinned commit, unless it already is.

    Returns the reason for a failure, which ``sys.exit`` reports.
    """
    if _is_pinned_and_clean():
        return None

    # Anything else (missing, another commit, local edits) is replaced whole:
    # a partial or modified checkout would make a green run mean something else.
    shutil.rmtree(CHECKOUT, ignore_errors=True)
    CHECKOUT.mkdir(parents=True)
    _git("init", "--quiet")
    _git("fetch", "--quiet", "--depth", "1", REPOSITORY, COMMIT)
    _git("checkout", "--quiet", "--detach", "FETCH_HEAD")

    head = _git("rev-parse", "HEAD")
    if head != COMMIT:
        return f"{REPOSITORY} checked out at {head}, expected {COMMIT}."

    return None


if __name__ == "__main__":
    sys.exit(main())
