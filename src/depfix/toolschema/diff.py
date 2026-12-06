"""Detect drift in the tools an AI agent calls.

An agent's tools (MCP servers, function-calling definitions) are an API whose
contract is a JSON Schema, and it changes without a version number. This module
locks a snapshot of the tool definitions and diffs a later copy against it, so
a removed tool or a newly required parameter is caught before the agent fails
at run time. Deterministic: no LLM, no network.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from depfix.core.models import BreakingChange, ChangeKind, ClassificationSource
from depfix.llmmodels.scan import iter_text_files, read_text

LOCK_VERSION = 1


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    schema: dict[str, Any]


class ToolChangeKind(StrEnum):
    TOOL_REMOVED = "tool_removed"
    TOOL_RENAMED = "tool_renamed"
    TOOL_ADDED = "tool_added"
    PARAM_REMOVED = "param_removed"
    PARAM_ADDED = "param_added"
    PARAM_NOW_REQUIRED = "param_now_required"
    PARAM_NOW_OPTIONAL = "param_now_optional"
    PARAM_TYPE_CHANGED = "param_type_changed"
    ENUM_VALUE_REMOVED = "enum_value_removed"
    ENUM_VALUE_ADDED = "enum_value_added"
    DESCRIPTION_CHANGED = "description_changed"


# Changes that make a call the agent already knows how to make fail.
BREAKING_KINDS = frozenset(
    {
        ToolChangeKind.TOOL_REMOVED,
        ToolChangeKind.TOOL_RENAMED,
        ToolChangeKind.PARAM_REMOVED,
        ToolChangeKind.PARAM_NOW_REQUIRED,
        ToolChangeKind.PARAM_TYPE_CHANGED,
        ToolChangeKind.ENUM_VALUE_REMOVED,
    }
)
_CHANGE_KIND = {
    ToolChangeKind.TOOL_REMOVED: ChangeKind.METHOD_REMOVED,
    ToolChangeKind.TOOL_RENAMED: ChangeKind.METHOD_RENAMED,
    ToolChangeKind.PARAM_REMOVED: ChangeKind.PARAM_REMOVED,
    ToolChangeKind.PARAM_NOW_REQUIRED: ChangeKind.PARAM_NOW_REQUIRED,
    ToolChangeKind.PARAM_TYPE_CHANGED: ChangeKind.PARAM_TYPE_CHANGED,
    ToolChangeKind.ENUM_VALUE_REMOVED: ChangeKind.ENUM_VALUE_REMOVED,
}


@dataclass(frozen=True)
class ToolChange:
    kind: ToolChangeKind
    tool: str
    param: str = ""  # dotted path inside the input schema; "" for tool-level changes
    old: str = ""
    new: str = ""

    @property
    def breaking(self) -> bool:
        return self.kind in BREAKING_KINDS

    @property
    def target(self) -> str:
        return f"{self.tool}.{self.param}" if self.param else self.tool

    @property
    def detail(self) -> str:
        if self.kind is ToolChangeKind.TOOL_RENAMED:
            return f"renamed to {self.new}"
        if self.kind is ToolChangeKind.PARAM_TYPE_CHANGED:
            return f"type {self.old} -> {self.new}"
        if self.kind is ToolChangeKind.ENUM_VALUE_REMOVED:
            return f"no longer accepts {self.old}"
        if self.kind is ToolChangeKind.ENUM_VALUE_ADDED:
            return f"now accepts {self.new}"
        return self.kind.value.replace("_", " ")


def load_tools(data: Any) -> dict[str, ToolDef]:
    """Read tool definitions from any of the common shapes.

    Accepts an MCP ``tools/list`` result (bare or inside a JSON-RPC ``result``),
    a depfix lock file, an OpenAI ``tools`` array (Chat Completions or
    Responses style) and an Anthropic ``tools`` array.
    """
    if isinstance(data, dict):
        data = data.get("result", data)
        data = data.get("tools") if isinstance(data, dict) else data
    if not isinstance(data, list):
        raise ValueError('expected a list of tools or an object with a "tools" list')
    tools: dict[str, ToolDef] = {}
    for raw in data:
        if not isinstance(raw, dict):
            raise ValueError(f"tool entry is not an object: {raw!r}")
        entry = raw["function"] if isinstance(raw.get("function"), dict) else raw
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"tool entry has no name: {raw!r}")
        schema = next(
            (entry[k] for k in ("inputSchema", "input_schema", "parameters") if k in entry), None
        )
        tools[name] = ToolDef(
            name, str(entry.get("description") or ""), schema if isinstance(schema, dict) else {}
        )
    return tools


def load_tools_file(path: Path) -> dict[str, ToolDef]:
    return load_tools(json.loads(path.read_text(encoding="utf-8")))


def lock_document(tools: dict[str, ToolDef], *, source: str = "") -> dict[str, Any]:
    """A stable, reviewable snapshot to commit next to the agent's code."""
    return {
        "version": LOCK_VERSION,
        "source": source,
        "tools": [
            {"name": t.name, "description": t.description, "inputSchema": t.schema}
            for t in sorted(tools.values(), key=lambda t: t.name)
        ],
    }


def _types(schema: dict[str, Any]) -> frozenset[str]:
    declared = schema.get("type")
    if isinstance(declared, str):
        return frozenset({declared})
    if isinstance(declared, list):
        return frozenset(str(t) for t in declared)
    return frozenset()


def _properties(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties")
    return properties if isinstance(properties, dict) else {}


def _type_label(types: frozenset[str]) -> str:
    return "|".join(sorted(types))


def _diff_schema(
    tool: str, path: str, old: dict[str, Any], new: dict[str, Any]
) -> list[ToolChange]:
    changes: list[ToolChange] = []
    old_types, new_types = _types(old), _types(new)
    # Widening ("string" -> "string|null") keeps every existing call valid.
    if path and old_types and new_types and not old_types <= new_types:
        changes.append(
            ToolChange(
                ToolChangeKind.PARAM_TYPE_CHANGED,
                tool,
                path,
                _type_label(old_types),
                _type_label(new_types),
            )
        )
    old_enum, new_enum = old.get("enum"), new.get("enum")
    if isinstance(old_enum, list) and isinstance(new_enum, list):
        changes.extend(
            ToolChange(ToolChangeKind.ENUM_VALUE_REMOVED, tool, path, old=json.dumps(value))
            for value in old_enum
            if value not in new_enum
        )
        changes.extend(
            ToolChange(ToolChangeKind.ENUM_VALUE_ADDED, tool, path, new=json.dumps(value))
            for value in new_enum
            if value not in old_enum
        )

    old_props = _properties(old)
    new_props = _properties(new)
    old_required = set(old.get("required") or [])
    new_required = set(new.get("required") or [])
    for name in sorted(old_props.keys() | new_props.keys()):
        child = f"{path}.{name}" if path else name
        if name not in new_props:
            changes.append(ToolChange(ToolChangeKind.PARAM_REMOVED, tool, child))
        elif name not in old_props:
            kind = (
                ToolChangeKind.PARAM_NOW_REQUIRED
                if name in new_required
                else ToolChangeKind.PARAM_ADDED
            )
            changes.append(ToolChange(kind, tool, child))
        else:
            if name in new_required and name not in old_required:
                changes.append(ToolChange(ToolChangeKind.PARAM_NOW_REQUIRED, tool, child))
            elif name in old_required and name not in new_required:
                changes.append(ToolChange(ToolChangeKind.PARAM_NOW_OPTIONAL, tool, child))
            if isinstance(old_props[name], dict) and isinstance(new_props[name], dict):
                changes.extend(_diff_schema(tool, child, old_props[name], new_props[name]))

    if isinstance(old.get("items"), dict) and isinstance(new.get("items"), dict):
        changes.extend(_diff_schema(tool, f"{path}[]", old["items"], new["items"]))
    return changes


def diff_tools(old: dict[str, ToolDef], new: dict[str, ToolDef]) -> list[ToolChange]:
    """Every difference between two tool sets, breaking changes first."""
    changes: list[ToolChange] = []
    removed = [old[name] for name in sorted(old.keys() - new.keys())]
    added = {name: new[name] for name in sorted(new.keys() - old.keys())}
    for tool in removed:
        # Same input schema under a new name is a rename, not a removal.
        twin = next((n for n, t in added.items() if tool.schema and t.schema == tool.schema), None)
        if twin is not None:
            del added[twin]
            changes.append(ToolChange(ToolChangeKind.TOOL_RENAMED, tool.name, new=twin))
        else:
            changes.append(ToolChange(ToolChangeKind.TOOL_REMOVED, tool.name))
    changes.extend(ToolChange(ToolChangeKind.TOOL_ADDED, name) for name in added)
    for name in sorted(old.keys() & new.keys()):
        if old[name].description != new[name].description:
            changes.append(ToolChange(ToolChangeKind.DESCRIPTION_CHANGED, name))
        changes.extend(_diff_schema(name, "", old[name].schema, new[name].schema))
    return sorted(changes, key=lambda c: (not c.breaking, c.tool, c.param, c.kind.value))


def to_breaking_change(change: ToolChange, *, server: str) -> BreakingChange:
    """Express a breaking tool change in depfix's own model (``--change-file`` JSON)."""
    if not change.breaking:
        raise ValueError(f"{change.kind.value} is not a breaking change")
    new_api = {
        ToolChangeKind.TOOL_RENAMED: change.new,
        ToolChangeKind.PARAM_NOW_REQUIRED: f"{change.tool}({change.param} required)",
        ToolChangeKind.PARAM_TYPE_CHANGED: f"{change.target}: {change.new}",
    }.get(change.kind, "")
    return BreakingChange(
        package=server,
        old_version="locked",
        new_version="current",
        old_api=change.target,
        new_api=new_api,
        description=f"Tool {change.target}: {change.detail}",
        migration_guide=f"Update every place the agent calls {change.tool} ({change.detail}).",
        kind=_CHANGE_KIND[change.kind],
        source=ClassificationSource.SPEC_DIFF,
        provider_id=server,
        call_site_hints=[change.tool],
    )


@dataclass(frozen=True)
class ToolReference:
    tool: str
    relpath: str
    line: int
    snippet: str


def find_tool_references(
    root: Path, tool_names: set[str], *, exclude: set[Path] | None = None
) -> list[ToolReference]:
    """Where a checkout mentions the given tool names (prompts, allow-lists, call code)."""
    if not tool_names:
        return []
    names = "|".join(re.escape(n) for n in sorted(tool_names, key=len, reverse=True))
    pattern = re.compile(rf"(?<![\w\-])({names})(?![\w\-])")
    found: list[ToolReference] = []
    for path in iter_text_files(root):
        if path.name.endswith(".lock.json") or (exclude and path.resolve() in exclude):
            continue
        text = read_text(path)
        if text is None:
            continue
        relpath = path.relative_to(root).as_posix()
        for number, line in enumerate(text.splitlines(), start=1):
            for name in dict.fromkeys(pattern.findall(line)):
                found.append(ToolReference(name, relpath, number, line.strip()[:160]))
    return found
