"""Tool and schema drift detection for AI agents."""

from depfix.toolschema.diff import (
    BREAKING_KINDS,
    ToolChange,
    ToolChangeKind,
    ToolDef,
    ToolReference,
    diff_tools,
    find_tool_references,
    load_tools,
    load_tools_file,
    lock_document,
    to_breaking_change,
)

__all__ = [
    "BREAKING_KINDS",
    "ToolChange",
    "ToolChangeKind",
    "ToolDef",
    "ToolReference",
    "diff_tools",
    "find_tool_references",
    "load_tools",
    "load_tools_file",
    "lock_document",
    "to_breaking_change",
]
