"""Check a change against a project's written rules.

Agents are given rules ("never edit the migrations folder", "no console.log")
and sometimes ignore them. Rules that can be checked mechanically are listed in
a small YAML file and evaluated against the diff, so a broken rule shows up as
a finding instead of being noticed in review, or not at all.

Only mechanical rules are supported; nothing here judges style or intent.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_KEYS = ("forbid_paths", "forbid_added", "require_tests_changed", "max_files_changed")


@dataclass(frozen=True)
class Rules:
    forbid_paths: tuple[str, ...] = ()  # globs that must not be touched
    forbid_added: tuple[str, ...] = ()  # regexes that must not appear in added lines
    require_tests_changed: bool = False  # a source change needs a test change
    max_files_changed: int | None = None


@dataclass
class ChangedFile:
    path: str
    added_lines: list[tuple[int, str]] = field(default_factory=list)  # (line number, text)


def load_rules(path: Path) -> Rules:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of rules")
    unknown = sorted(set(data) - set(_KEYS))
    if unknown:
        raise ValueError(f"{path}: unknown rule(s) {', '.join(unknown)} (use: {', '.join(_KEYS)})")
    patterns = tuple(str(p) for p in data.get("forbid_added") or ())
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"{path}: bad pattern {pattern!r}: {exc}") from exc
    limit = data.get("max_files_changed")
    return Rules(
        forbid_paths=tuple(str(p) for p in data.get("forbid_paths") or ()),
        forbid_added=patterns,
        require_tests_changed=bool(data.get("require_tests_changed", False)),
        max_files_changed=int(limit) if limit is not None else None,
    )


def parse_diff(diff: str) -> list[ChangedFile]:
    """Changed files and their added lines from ``git diff --unified=0`` output."""
    files: list[ChangedFile] = []
    current: ChangedFile | None = None
    line_no = 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current = None
            if target != "/dev/null":
                current = ChangedFile(target[2:] if target.startswith("b/") else target)
                files.append(current)
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            line_no = int(match.group(1)) if match else 0
        elif current is not None and line.startswith("+"):
            current.added_lines.append((line_no, line[1:]))
            line_no += 1
    return files


def check_rules(
    rules: Rules, files_changed: list[str], added: list[ChangedFile], *, is_test_file
) -> list[str]:
    """Every rule the change breaks, as one sentence each."""
    found: list[str] = []
    for pattern in rules.forbid_paths:
        hits = [f for f in files_changed if fnmatch.fnmatch(f, pattern)]
        if hits:
            shown = ", ".join(hits[:3]) + (f" (+{len(hits) - 3} more)" if len(hits) > 3 else "")
            found.append(f"changed protected path `{pattern}`: {shown}")
    for pattern in rules.forbid_added:
        regex = re.compile(pattern)
        hits = [
            f"{changed.path}:{number}"
            for changed in added
            for number, text in changed.added_lines
            if regex.search(text)
        ]
        if hits:
            shown = ", ".join(hits[:3]) + (f" (+{len(hits) - 3} more)" if len(hits) > 3 else "")
            found.append(f"added forbidden pattern `{pattern}` at {shown}")
    if rules.require_tests_changed:
        sources = [f for f in files_changed if not is_test_file(f)]
        if sources and len(sources) == len(files_changed):
            found.append("changed source files without changing any test file")
    if rules.max_files_changed is not None and len(files_changed) > rules.max_files_changed:
        found.append(f"changed {len(files_changed)} files (limit is {rules.max_files_changed})")
    return found
