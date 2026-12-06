"""Unit tests for agent tool-definition snapshots and drift detection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console

from depfix import cli
from depfix.cli import build_parser
from depfix.core.models import ChangeKind
from depfix.core.serde import breaking_change_from_dict
from depfix.toolschema import (
    ToolChangeKind,
    diff_tools,
    find_tool_references,
    load_tools,
    lock_document,
    to_breaking_change,
)

SEARCH = {
    "name": "search_issues",
    "description": "Search issues",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "state": {"type": "string", "enum": ["open", "closed", "all"]},
            "limit": {"type": "integer"},
            "filter": {"type": "object", "properties": {"label": {"type": "string"}}},
        },
        "required": ["query"],
    },
}
CREATE = {
    "name": "create_issue",
    "description": "Create an issue",
    "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}},
}


def _tools(*defs: dict) -> dict:
    return load_tools({"tools": list(defs)})


def _with(tool: dict, **schema_overrides) -> dict:
    copy = json.loads(json.dumps(tool))
    copy["inputSchema"].update(schema_overrides)
    return copy


def _kinds(old: dict, new: dict) -> list[tuple[str, str, str]]:
    return [(c.kind.value, c.tool, c.param) for c in diff_tools(old, new)]


# ── loading ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "data",
    [
        {"tools": [SEARCH]},  # MCP tools/list result
        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [SEARCH]}},  # full JSON-RPC reply
        [{"name": "search_issues", "input_schema": SEARCH["inputSchema"]}],  # Anthropic
        [  # OpenAI Chat Completions
            {
                "type": "function",
                "function": {"name": "search_issues", "parameters": SEARCH["inputSchema"]},
            }
        ],
        [{"type": "function", "name": "search_issues", "parameters": SEARCH["inputSchema"]}],
    ],
)
def test_load_tools_accepts_common_shapes(data) -> None:
    tools = load_tools(data)
    assert list(tools) == ["search_issues"]
    assert tools["search_issues"].schema == SEARCH["inputSchema"]


@pytest.mark.parametrize("data", [{"nope": 1}, "text", [{"description": "no name"}], [1]])
def test_load_tools_rejects_unreadable_input(data) -> None:
    with pytest.raises(ValueError):
        load_tools(data)


def test_lock_document_round_trips_and_is_sorted() -> None:
    document = lock_document(_tools(SEARCH, CREATE), source="github")
    assert [t["name"] for t in document["tools"]] == ["create_issue", "search_issues"]
    assert diff_tools(_tools(SEARCH, CREATE), load_tools(document)) == []


# ── diffing ──────────────────────────────────────────────────────────────────


def test_identical_tools_have_no_drift() -> None:
    assert diff_tools(_tools(SEARCH), _tools(SEARCH)) == []


def test_removed_and_added_tools() -> None:
    changes = diff_tools(_tools(SEARCH, CREATE), _tools(SEARCH))
    assert [(c.kind, c.tool, c.breaking) for c in changes] == [
        (ToolChangeKind.TOOL_REMOVED, "create_issue", True)
    ]
    changes = diff_tools(_tools(SEARCH), _tools(SEARCH, CREATE))
    assert [(c.kind, c.breaking) for c in changes] == [(ToolChangeKind.TOOL_ADDED, False)]


def test_same_schema_under_a_new_name_is_a_rename() -> None:
    renamed = {**SEARCH, "name": "issues_search"}
    (change,) = diff_tools(_tools(SEARCH), _tools(renamed))
    assert change.kind is ToolChangeKind.TOOL_RENAMED
    assert (change.tool, change.new, change.breaking) == ("search_issues", "issues_search", True)


def test_parameter_changes_are_classified() -> None:
    props = json.loads(json.dumps(SEARCH["inputSchema"]["properties"]))
    del props["limit"]  # removed
    props["query"] = {"type": "array"}  # type changed
    props["state"]["enum"] = ["open", "closed", "merged"]  # one removed, one added
    props["repo"] = {"type": "string"}  # new and required
    props["cursor"] = {"type": "string"}  # new and optional
    props["filter"]["properties"] = {}  # nested removal
    new = _with(SEARCH, properties=props, required=["query", "repo"])
    assert _kinds(_tools(SEARCH), _tools(new)) == [
        ("param_removed", "search_issues", "filter.label"),
        ("param_removed", "search_issues", "limit"),
        ("param_type_changed", "search_issues", "query"),
        ("param_now_required", "search_issues", "repo"),
        ("enum_value_removed", "search_issues", "state"),
        ("param_added", "search_issues", "cursor"),
        ("enum_value_added", "search_issues", "state"),
    ]


def test_existing_optional_parameter_becoming_required_is_breaking() -> None:
    new = _with(SEARCH, required=["query", "limit"])
    (change,) = diff_tools(_tools(SEARCH), _tools(new))
    assert (change.kind, change.param, change.breaking) == (
        ToolChangeKind.PARAM_NOW_REQUIRED,
        "limit",
        True,
    )


def test_relaxations_are_not_breaking() -> None:
    props = json.loads(json.dumps(SEARCH["inputSchema"]["properties"]))
    props["limit"] = {"type": ["integer", "null"]}  # widened type
    new = _with(SEARCH, properties=props, required=[])
    new["description"] = "Search issues and pull requests"
    changes = diff_tools(_tools(SEARCH), _tools(new))
    assert [(c.kind.value, c.param) for c in changes] == [
        ("description_changed", ""),
        ("param_now_optional", "query"),
    ]
    assert not any(c.breaking for c in changes)


def test_array_item_schemas_are_compared() -> None:
    def tool(item_type: str) -> dict:
        schema = {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": item_type}}},
        }
        return {"name": "close", "inputSchema": schema}

    (change,) = diff_tools(_tools(tool("integer")), _tools(tool("string")))
    assert (change.kind, change.param) == (ToolChangeKind.PARAM_TYPE_CHANGED, "ids[]")
    assert change.detail == "type integer -> string"


# ── BreakingChange bridge and repo references ────────────────────────────────


def test_breaking_changes_convert_to_change_file_json() -> None:
    props = dict(SEARCH["inputSchema"]["properties"])
    del props["limit"]
    changes = diff_tools(
        _tools(SEARCH, CREATE), _tools(_with(SEARCH, properties=props, required=["query", "state"]))
    )
    converted = [to_breaking_change(c, server="github-mcp") for c in changes]
    assert [(c.kind, c.old_api) for c in converted] == [
        (ChangeKind.METHOD_REMOVED, "create_issue"),
        (ChangeKind.PARAM_REMOVED, "search_issues.limit"),
        (ChangeKind.PARAM_NOW_REQUIRED, "search_issues.state"),
    ]
    from depfix.core.serde import breaking_change_to_dict

    for change in converted:
        assert breaking_change_from_dict(breaking_change_to_dict(change)) == change


def test_non_breaking_change_cannot_become_a_breaking_change() -> None:
    (added,) = diff_tools(_tools(SEARCH), _tools(SEARCH, CREATE))
    with pytest.raises(ValueError):
        to_breaking_change(added, server="x")


def test_find_tool_references_matches_whole_names_only(tmp_path: Path) -> None:
    (tmp_path / "agent.py").write_text(
        'ALLOWED = ["search_issues", "search_issues_v2"]\nsession.call_tool("search_issues", {})\n'
    )
    (tmp_path / "tools.lock.json").write_text('{"tools": [{"name": "search_issues"}]}')
    refs = find_tool_references(tmp_path, {"search_issues"})
    assert [(r.relpath, r.line) for r in refs] == [("agent.py", 1), ("agent.py", 2)]
    assert find_tool_references(tmp_path, set()) == []


# ── CLI ──────────────────────────────────────────────────────────────────────


def _run(monkeypatch, argv: list[str]) -> tuple[int, str]:
    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    code = cli._cmd_tools(build_parser().parse_args(argv))
    return code, recorder.export_text()


def test_cli_snapshot_then_diff(tmp_path: Path, monkeypatch) -> None:
    old, new, lock = tmp_path / "old.json", tmp_path / "new.json", tmp_path / "tools.lock.json"
    old.write_text(json.dumps({"tools": [SEARCH, CREATE]}))
    new.write_text(json.dumps({"tools": [SEARCH]}))
    (tmp_path / "agent.py").write_text('call_tool("create_issue")\n')

    code, out = _run(
        monkeypatch,
        ["tools", "snapshot", "--from", str(old), "--out", str(lock), "--server", "github-mcp"],
    )
    assert code == 0 and "Locked 2 tool(s)" in out

    code, out = _run(monkeypatch, ["tools", "diff", "--lock", str(lock), "--new", str(old)])
    assert code == 0 and "No drift" in out

    changes_dir = tmp_path / "changes"
    argv = ["tools", "diff", "--lock", str(lock), "--new", str(new), "--check"]
    argv += ["--path", str(tmp_path), "--emit-changes", str(changes_dir)]
    code, out = _run(monkeypatch, argv)
    assert code == 1
    assert "BREAKING" in out and "create_issue" in out and "agent.py:1" in out
    (emitted,) = sorted(changes_dir.iterdir())
    change = breaking_change_from_dict(json.loads(emitted.read_text()))
    assert (change.package, change.old_api) == ("github-mcp", "create_issue")

    # --update accepts the new definitions, so the next diff is clean.
    _run(monkeypatch, ["tools", "diff", "--lock", str(lock), "--new", str(new), "--update"])
    code, out = _run(
        monkeypatch, ["tools", "diff", "--lock", str(lock), "--new", str(new), "--check"]
    )
    assert code == 0 and "No drift" in out


def test_cli_reports_unreadable_input(tmp_path: Path, monkeypatch) -> None:
    code, out = _run(monkeypatch, ["tools", "snapshot", "--from", str(tmp_path / "missing.json")])
    assert code == 2 and "Error" in out
