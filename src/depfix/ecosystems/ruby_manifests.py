"""Conservative Gemfile dependency-drift edits."""

from __future__ import annotations

from pathlib import Path

from depfix.codemods.lockfile import dependency_drift_policy
from depfix.core.models import BreakingChange
from depfix.ecosystems.version_bumps import DeclarationBump, drift_declaration_bumps


def build_ruby_dependency_drift_bumps(
    root: Path, change: BreakingChange, *, policy: str | None = None
) -> list[DeclarationBump]:
    """Gemfile/gemspec edits that move ``change.package`` to ``change.new_version``."""
    return drift_declaration_bumps(
        root,
        "ruby",
        change.package,
        change.old_version,
        change.new_version,
        policy or dependency_drift_policy(change),
    ).bumps
