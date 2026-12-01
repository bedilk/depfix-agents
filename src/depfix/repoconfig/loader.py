"""Load and validate a repo's ``.depfix.yml``.

Fails loudly on malformed input, following the same convention as
:mod:`depfix.providers.loader`: a repo owner who mistypes a field should
get a descriptive error, not a config that silently falls back to
"pipeline disabled" or, worse, "everything allowed".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from depfix.repoconfig.models import (
    _UPDATE_TYPES,
    _WEEKDAYS,
    SUPPORTED_VERSION,
    GroupRule,
    IgnoreRule,
    PathFilter,
    ProviderFilter,
    RepoConfig,
    Schedule,
)

_KNOWN_FIELDS = {
    "version",
    "enabled",
    "base_branch",
    "verify",
    "open_pr",
    "draft_pr",
    "max_changes_per_run",
    "max_repo_mb",
    "providers",
    "paths",
    "ignore",
    "schedule",
    "labels",
    "reviewers",
    "assignees",
    "groups",
}
_KNOWN_FILTER_FIELDS = {"include", "exclude"}


class RepoConfigError(ValueError):
    """A repo's ``.depfix.yml`` is missing, malformed, or uses an
    unsupported ``version``."""


def load_repo_config(path: str | Path) -> RepoConfig:
    """Read and parse ``path`` as a ``.depfix.yml``."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"repo config not found: {file_path}")
    return parse_repo_config(file_path.read_text(encoding="utf-8"), where=str(file_path))


def parse_repo_config(text: str, *, where: str = "<string>") -> RepoConfig:
    """Parse already-read ``.depfix.yml`` text. Split out from
    :func:`load_repo_config` so callers that fetch the file over the
    GitHub API (no local path) can validate it too."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise RepoConfigError(f"{where}: invalid YAML ({exc})") from exc

    if not isinstance(data, dict):
        raise RepoConfigError(f"{where}: top-level document must be a mapping")

    unknown = set(data) - _KNOWN_FIELDS
    if unknown:
        raise RepoConfigError(f"{where}: unknown field(s): {', '.join(sorted(unknown))}")

    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise RepoConfigError(f"{where}: 'version' is required and must be an integer")
    if version != SUPPORTED_VERSION:
        raise RepoConfigError(
            f"{where}: unsupported version {version!r} (depfix supports version {SUPPORTED_VERSION})"
        )

    ignore, ignore_rules = _parse_ignore(data.get("ignore"), f"{where}.ignore")
    return RepoConfig(
        version=version,
        enabled=_bool(data, "enabled", default=True, where=where),
        base_branch=_optional_str(data.get("base_branch"), f"{where}.base_branch"),
        verify=_bool(data, "verify", default=True, where=where),
        open_pr=_bool(data, "open_pr", default=True, where=where),
        draft_pr=_bool(data, "draft_pr", default=False, where=where),
        max_changes_per_run=_optional_positive_int(
            data.get("max_changes_per_run"), f"{where}.max_changes_per_run"
        ),
        providers=_parse_filter(data.get("providers"), f"{where}.providers", cls=ProviderFilter),
        paths=_parse_filter(data.get("paths"), f"{where}.paths", cls=PathFilter),
        ignore=ignore,
        ignore_rules=ignore_rules,
        schedule=_parse_schedule(data.get("schedule"), f"{where}.schedule"),
        labels=_str_tuple(data.get("labels"), f"{where}.labels"),
        reviewers=_str_tuple(data.get("reviewers"), f"{where}.reviewers"),
        assignees=_str_tuple(data.get("assignees"), f"{where}.assignees"),
        groups=_parse_groups(data.get("groups"), f"{where}.groups"),
        max_repo_mb=_optional_positive_int(data.get("max_repo_mb"), f"{where}.max_repo_mb"),
    )


def _bool(data: dict[str, Any], key: str, *, default: bool, where: str) -> bool:
    if key not in data:
        return default
    value = data[key]
    if not isinstance(value, bool):
        raise RepoConfigError(f"{where}.{key}: must be a boolean")
    return value


def _optional_str(raw: Any, where: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise RepoConfigError(f"{where}: must be a non-empty string")
    return raw.strip()


def _optional_positive_int(raw: Any, where: str) -> int | None:
    if raw is None:
        return None
    if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
        raise RepoConfigError(f"{where}: must be a positive integer")
    return raw


def _str_tuple(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and x for x in raw):
        raise RepoConfigError(f"{where}: must be a list of non-empty strings")
    return tuple(raw)


def _parse_filter(raw: Any, where: str, *, cls: type[ProviderFilter] | type[PathFilter]) -> Any:
    if raw is None:
        return cls()
    if not isinstance(raw, dict):
        raise RepoConfigError(f"{where}: must be a mapping")
    unknown = set(raw) - _KNOWN_FILTER_FIELDS
    if unknown:
        raise RepoConfigError(f"{where}: unknown field(s): {', '.join(sorted(unknown))}")
    return cls(
        include=_str_tuple(raw.get("include"), f"{where}.include"),
        exclude=_str_tuple(raw.get("exclude"), f"{where}.exclude"),
    )


def _parse_ignore(raw: Any, where: str) -> tuple[tuple[str, ...], tuple[IgnoreRule, ...]]:
    """``ignore`` entries: a string (provider id or change key glob), or
    ``{dependency: NAME, versions: [GLOB, ...]}``."""
    if raw is None:
        return (), ()
    if not isinstance(raw, list):
        raise RepoConfigError(f"{where}: must be a list")
    strings: list[str] = []
    rules: list[IgnoreRule] = []
    for i, item in enumerate(raw):
        if isinstance(item, str) and item:
            strings.append(item)
            continue
        if not isinstance(item, dict):
            raise RepoConfigError(f"{where}[{i}]: must be a string or a mapping")
        unknown = set(item) - {"dependency", "versions"}
        if unknown:
            raise RepoConfigError(f"{where}[{i}]: unknown field(s): {', '.join(sorted(unknown))}")
        dependency = _optional_str(item.get("dependency"), f"{where}[{i}].dependency")
        if dependency is None:
            raise RepoConfigError(f"{where}[{i}].dependency: is required")
        versions = item.get("versions")
        if isinstance(versions, str):
            versions = [versions]
        rules.append(IgnoreRule(dependency, _str_tuple(versions, f"{where}[{i}].versions")))
    return tuple(strings), tuple(rules)


def _parse_schedule(raw: Any, where: str) -> Schedule:
    if raw is None:
        return Schedule()
    if isinstance(raw, str):
        raw = {"interval": raw}
    if not isinstance(raw, dict):
        raise RepoConfigError(f"{where}: must be a mapping or daily/weekly/monthly")
    unknown = set(raw) - {"interval", "day"}
    if unknown:
        raise RepoConfigError(f"{where}: unknown field(s): {', '.join(sorted(unknown))}")
    interval = str(raw.get("interval", "daily")).lower()
    if interval not in ("daily", "weekly", "monthly"):
        raise RepoConfigError(f"{where}.interval: must be daily, weekly or monthly")
    day = str(raw.get("day", "monday")).lower()
    if day not in _WEEKDAYS:
        raise RepoConfigError(f"{where}.day: must be a weekday name")
    return Schedule(interval=interval, day=day)


def _parse_groups(raw: Any, where: str) -> tuple[GroupRule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise RepoConfigError(f"{where}: must be a mapping of group name to rules")
    groups: list[GroupRule] = []
    for name, rule in raw.items():
        here = f"{where}.{name}"
        if not isinstance(name, str) or not name.strip():
            raise RepoConfigError(f"{where}: group names must be non-empty strings")
        if not isinstance(rule, dict):
            raise RepoConfigError(f"{here}: must be a mapping")
        unknown = set(rule) - {"patterns", "exclude_patterns", "update_types"}
        if unknown:
            raise RepoConfigError(f"{here}: unknown field(s): {', '.join(sorted(unknown))}")
        patterns = _str_tuple(rule.get("patterns"), f"{here}.patterns")
        if not patterns:
            raise RepoConfigError(f"{here}.patterns: at least one pattern is required")
        types = _str_tuple(rule.get("update_types"), f"{here}.update_types") or _UPDATE_TYPES
        bad = set(types) - set(_UPDATE_TYPES)
        if bad:
            raise RepoConfigError(f"{here}.update_types: unknown {', '.join(sorted(bad))}")
        groups.append(
            GroupRule(
                name=name.strip(),
                patterns=patterns,
                exclude_patterns=_str_tuple(
                    rule.get("exclude_patterns"), f"{here}.exclude_patterns"
                ),
                update_types=types,
            )
        )
    return tuple(groups)
