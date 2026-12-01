"""Add entries to a repository's ``.depfix.yml`` without disturbing the rest.

Comment commands (``@depfix ignore this version``) write their decision into
the config file, so the rule is visible and reviewable in the repository
instead of living in depfix's database. Edits are textual where possible, so
comments and formatting survive; the result is always re-validated.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from depfix.repoconfig.loader import parse_repo_config
from depfix.repoconfig.models import SUPPORTED_VERSION


def ignore_entry_yaml(entry: str | dict[str, Any], indent: str = "  ") -> str:
    if isinstance(entry, str):
        return f"{indent}- {_scalar(entry)}\n"
    lines = [f"{indent}- dependency: {_scalar(entry['dependency'])}\n"]
    if entry.get("versions"):
        # Always quoted: an unquoted 7.0 would load as a float.
        versions = ", ".join(_quoted(v) for v in entry["versions"])
        lines.append(f"{indent}  versions: [{versions}]\n")
    return "".join(lines)


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _scalar(value: str) -> str:
    return (
        value
        if re.fullmatch(r"[A-Za-z0-9_.\-/@]+", value) and value[0] not in "@*"
        else ('"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"')
    )


def _already_present(data: dict, entry: str | dict[str, Any]) -> bool:
    for item in data.get("ignore") or []:
        if item == entry:
            return True
        if (
            isinstance(item, dict)
            and isinstance(entry, dict)
            and item.get("dependency") == entry.get("dependency")
            and (
                not item.get("versions")
                or set(entry.get("versions") or []) <= set(item.get("versions") or [])
            )
        ):
            return True
    return False


def add_ignore(text: str | None, entry: str | dict[str, Any]) -> str | None:
    """``.depfix.yml`` text with ``entry`` added to ``ignore``.

    ``entry`` is a provider id / change key (str) or
    ``{"dependency": NAME, "versions": [GLOB, ...]}``. Returns None when the
    file already ignores it.
    """
    if not text or not text.strip():
        fresh = f"version: {SUPPORTED_VERSION}\nignore:\n{ignore_entry_yaml(entry)}"
        parse_repo_config(fresh)
        return fresh
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError(".depfix.yml is not a mapping")
    if _already_present(data, entry):
        return None

    new: str | None = _textual_insert(text, entry)
    if new is None or (yaml.safe_load(new) or {}).get("ignore") != [
        *(data.get("ignore") or []),
        entry,
    ]:
        data["ignore"] = [*(data.get("ignore") or []), entry]
        new = yaml.safe_dump(data, sort_keys=False)
    parse_repo_config(new)
    return new


def _textual_insert(text: str, entry: str | dict[str, Any]) -> str | None:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    header = next((i for i, line in enumerate(lines) if re.match(r"^ignore\s*:", line)), None)
    if header is None:
        return "".join(lines) + "ignore:\n" + ignore_entry_yaml(entry)
    if re.match(r"^ignore\s*:\s*\[\s*\]\s*(#.*)?$", lines[header].rstrip("\n")):
        lines[header] = "ignore:\n"
    elif not re.match(r"^ignore\s*:\s*(#.*)?$", lines[header].rstrip("\n")):
        return None  # flow style list: let the YAML fallback handle it
    end = header + 1
    indent = "  "
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.startswith((" ", "\t", "-")):
            break
        match = re.match(r"^(\s*)- ", line)
        if match and end == header + 1:
            indent = match.group(1)
        end += 1
    while end > header + 1 and not lines[end - 1].strip():
        end -= 1
    lines.insert(end, ignore_entry_yaml(entry, indent))
    return "".join(lines)
