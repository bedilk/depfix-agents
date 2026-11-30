"""Data model for a repo's opt-in ``.depfix.yml`` pipeline config.

A repo is only touched by the fleet orchestrator (Week 6) if it has a
``.depfix.yml`` at its root -- this file is the entire opt-in surface, so
its schema is versioned and validated strictly (see
:mod:`depfix.repoconfig.loader`): a malformed config must fail loudly
rather than silently disabling the repo or silently allowing everything.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from functools import lru_cache

SUPPORTED_VERSION = 1


@lru_cache(maxsize=256)
def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a segment-aware glob into a compiled, anchored regex.

    Unlike :func:`fnmatch.fnmatch`, ``*`` never crosses a ``/`` -- it only
    matches within one path/id segment. ``**`` matches zero or more whole
    segments (``**/foo`` also matches bare ``foo``; ``src/**`` matches
    everything under ``src/``). This matters for both provider ids
    (``openai-*`` should not accidentally match something with a slash in
    it) and file paths (``tests/**`` must not also match ``tests-utils/x``).
    """
    i, n = 0, len(pattern)
    out: list[str] = ["^"]
    while i < n:
        char = pattern[i]
        if char == "*":
            if pattern[i : i + 2] == "**":
                j = i
                while j < n and pattern[j] == "*":
                    j += 1
                if j < n and pattern[j] == "/":
                    out.append("(?:.*/)?")
                    j += 1
                else:
                    out.append(".*")
                i = j
                continue
            out.append("[^/]*")
            i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(char))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def glob_match(value: str, pattern: str) -> bool:
    """``True`` if ``value`` matches the segment-aware glob ``pattern``."""
    return _glob_to_regex(pattern).fullmatch(value) is not None


@dataclasses.dataclass(frozen=True)
class ProviderFilter:
    """Which provider ids the pipeline is allowed to act on for this repo.

    ``exclude`` always wins over ``include`` -- a repo owner who excludes a
    provider must be able to trust that no include pattern added later (by
    them or by a shared template) can re-enable it by accident. An empty
    ``include`` means "no restriction" (everything not excluded is
    allowed), not "nothing is allowed".
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def allows(self, provider_id: str) -> bool:
        if any(glob_match(provider_id, pattern) for pattern in self.exclude):
            return False
        if not self.include:
            return True
        return any(glob_match(provider_id, pattern) for pattern in self.include)


@dataclasses.dataclass(frozen=True)
class PathFilter:
    """Which repo-relative file paths the pipeline is allowed to edit.

    Same exclude-wins-over-include semantics as :class:`ProviderFilter`,
    applied to :class:`~depfix.apply.models.FileEdit.relpath` instead of a
    provider id.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def allows(self, relpath: str) -> bool:
        if any(glob_match(relpath, pattern) for pattern in self.exclude):
            return False
        if not self.include:
            return True
        return any(glob_match(relpath, pattern) for pattern in self.include)


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@dataclasses.dataclass(frozen=True)
class Schedule:
    """How often scheduled runs act (``.depfix.yml`` ``schedule``).

    A workflow's cron decides when depfix *can* run; this decides on which of
    those runs it does work. Manual runs and comment commands always act.
    """

    interval: str = "daily"  # daily | weekly | monthly
    day: str = "monday"  # weekly only

    def is_due(self, when: datetime.date) -> bool:
        if self.interval == "weekly":
            return _WEEKDAYS[when.weekday()] == self.day
        if self.interval == "monthly":
            return when.day == 1
        return True


@dataclasses.dataclass(frozen=True)
class IgnoreRule:
    """``ignore: [{dependency: openai, versions: ["7.*"]}]`` -- skip some or
    all versions of one dependency. No ``versions`` means every version."""

    dependency: str
    versions: tuple[str, ...] = ()

    def matches(self, package: str, version: str) -> bool:
        if not glob_match(package, self.dependency):
            return False
        return not self.versions or any(glob_match(version, v) for v in self.versions)


_UPDATE_TYPES = ("major", "minor", "patch")


@dataclasses.dataclass(frozen=True)
class GroupRule:
    """``groups: {aws: {patterns: ["@aws-sdk/*"], update_types: [minor, patch]}}``
    -- dependencies matching ``patterns`` share one pull request."""

    name: str
    patterns: tuple[str, ...]
    exclude_patterns: tuple[str, ...] = ()
    update_types: tuple[str, ...] = _UPDATE_TYPES

    def matches(self, package: str, update_type: str) -> bool:
        if any(glob_match(package, p) for p in self.exclude_patterns):
            return False
        return update_type in self.update_types and any(
            glob_match(package, p) for p in self.patterns
        )


def update_type(old: str, new: str) -> str:
    """``major`` / ``minor`` / ``patch`` for a version move (major when unknown)."""
    a = [int(x) for x in re.findall(r"\d+", old)[:3]]
    b = [int(x) for x in re.findall(r"\d+", new)[:3]]
    if not a or not b:
        return "major"
    a, b = [*a, 0, 0, 0][:3], [*b, 0, 0, 0][:3]
    if a[0] != b[0]:
        return "major"
    return "minor" if a[1] != b[1] else "patch"


@dataclasses.dataclass(frozen=True)
class RepoConfig:
    """Parsed, validated contents of one repo's ``.depfix.yml``."""

    version: int
    enabled: bool = True
    base_branch: str | None = None
    verify: bool = True
    open_pr: bool = True
    draft_pr: bool = False
    max_changes_per_run: int | None = None
    providers: ProviderFilter = dataclasses.field(default_factory=ProviderFilter)
    paths: PathFilter = dataclasses.field(default_factory=PathFilter)
    ignore: tuple[str, ...] = ()
    triage_rules: tuple = ()
    group_prs_by: str = "provider"
    max_repo_mb: int | None = None
    ignore_rules: tuple[IgnoreRule, ...] = ()
    schedule: Schedule = dataclasses.field(default_factory=Schedule)
    labels: tuple[str, ...] = ()
    reviewers: tuple[str, ...] = ()
    assignees: tuple[str, ...] = ()
    groups: tuple[GroupRule, ...] = ()

    def ignores_version(self, package: str, version: str) -> bool:
        return any(rule.matches(package, version) for rule in self.ignore_rules)

    def group_for(self, package: str, old: str, new: str) -> GroupRule | None:
        kind = update_type(old, new)
        return next((g for g in self.groups if g.matches(package, kind)), None)

    def is_ignored(self, *, provider_id: str, dedupe_key: str) -> bool:
        """Tenant instructions: an unconditional skip list matched against
        either the provider id or the change's
        :attr:`~depfix.core.models.BreakingChange.dedupe_key`. Checked
        first, ahead of any other orchestrator policy -- a repo owner who
        says "don't touch this" must never be overridden by ``--force`` or
        by capability/bookkeeping checks that run after it.
        """
        return any(
            glob_match(provider_id, pattern) or glob_match(dedupe_key, pattern)
            for pattern in self.ignore
        )
