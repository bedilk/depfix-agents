"""Conservative PyPI dependency-drift manifest edits.

The npm writer lives in :mod:`depfix.codemods.lockfile`; the PyPI and
RubyGems declaration writer lives in :mod:`depfix.ecosystems.version_bumps`.
This module keeps the drift entry point. Lockfile refresh is left to the
Python package-manager adapter.
"""

from __future__ import annotations

from pathlib import Path

from depfix.codemods.lockfile import dependency_drift_policy
from depfix.core.models import BreakingChange
from depfix.ecosystems.version_bumps import DeclarationBump, drift_declaration_bumps


def build_pypi_dependency_drift_bumps(
    root: Path, change: BreakingChange, *, policy: str | None = None
) -> list[DeclarationBump]:
    """Declaration edits that move ``change.package`` to ``change.new_version``.

    Operators are kept (``>=1.0`` -> ``>=1.4.3``, ``^1.2`` -> ``^1.4.3``). A major
    step is included when ``policy`` is ``review_pr`` (the default policy for
    one), so the PR can be opened for review.
    """
    return drift_declaration_bumps(
        root,
        "python",
        change.package,
        change.old_version,
        change.new_version,
        policy or dependency_drift_policy(change),
    ).bumps
