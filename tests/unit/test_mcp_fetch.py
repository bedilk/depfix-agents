"""Unit tests for reading tool definitions from a live MCP server."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from depfix import cli
from depfix.cli import build_parser
from depfix.toolschema.fetch import McpError, fetch_tools_http, fetch_tools_stdio

# A minimal MCP server on stdio: two pages of tools, and a log line on stdout.
SERVER = r"""
import json, sys
print("starting up")
sys.stdout.flush()
ready = False
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "notifications/initialized":
        ready = True
        continue
    elif method == "tools/list" and ready:
        if msg.get("params", {}).get("cursor") == "p2":
            result = {"tools": [{"name": "close_ticket", "inputSchema": {"type": "object"}}]}
        else:
            result = {"tools": [{"name": "create_ticket", "description": "Create",
                                 "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}}}],
                      "nextCursor": "p2"}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -1, "message": "not ready"}}))
        sys.stdout.flush()
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}))
    sys.stdout.flush()
"""


@pytest.fixture
def server(tmp_path: Path) -> str:
    path = tmp_path / "server.py"
    path.write_text(SERVER)
    return f"{sys.executable} {path}"


def test_stdio_handshake_and_pagination(server: str) -> None:
    tools = fetch_tools_stdio(server, timeout=20)
    assert [t["name"] for t in tools] == ["create_ticket", "close_ticket"]
    assert tools[0]["inputSchema"]["properties"] == {"title": {"type": "string"}}


def test_stdio_errors_are_reported() -> None:
    with pytest.raises(McpError, match="could not start"):
        fetch_tools_stdio("no-such-mcp-server-xyz")
    with pytest.raises(McpError, match="closed or timed out before answering initialize"):
        fetch_tools_stdio(f"{sys.executable} -c pass", timeout=10)
    with pytest.raises(McpError, match="closed or timed out"):
        fetch_tools_stdio(f"{sys.executable} -c 'import time; time.sleep(30)'", timeout=0.5)


def _http_client(*, sse: bool = False, fail: bool = False) -> tuple[httpx.Client, list[dict]]:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        seen.append(
            {
                "method": message["method"],
                "session": request.headers.get("mcp-session-id"),
                "auth": request.headers.get("authorization"),
            }
        )
        if fail:
            return httpx.Response(401)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            result: dict = {"protocolVersion": "2025-06-18", "capabilities": {}}
        elif message.get("params", {}).get("cursor"):
            result = {"tools": [{"name": "b"}]}
        else:
            result = {"tools": [{"name": "a"}], "nextCursor": "next"}
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        headers = {"mcp-session-id": "s1"}
        if sse:
            body = f"event: message\ndata: {json.dumps(reply)}\n\n"
            return httpx.Response(
                200, text=body, headers={**headers, "content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=reply, headers=headers)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


@pytest.mark.parametrize("sse", [False, True])
def test_http_handshake_session_and_pagination(sse: bool) -> None:
    client, seen = _http_client(sse=sse)
    tools = fetch_tools_http("https://mcp.example/mcp", token="secret", client=client)
    assert [t["name"] for t in tools] == ["a", "b"]
    assert [s["method"] for s in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/list",
    ]
    assert [s["session"] for s in seen] == [None, "s1", "s1", "s1"]
    assert {s["auth"] for s in seen} == {"Bearer secret"}


def test_http_errors_are_reported() -> None:
    client, _ = _http_client(fail=True)
    with pytest.raises(McpError, match="initialize failed: HTTP 401"):
        fetch_tools_http("https://mcp.example/mcp", client=client)


def test_cli_snapshot_and_diff_from_a_live_server(server: str, tmp_path: Path, monkeypatch) -> None:
    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    lock = tmp_path / "tools.lock.json"
    parse = build_parser().parse_args

    assert (
        cli._cmd_tools(parse(["tools", "snapshot", "--mcp-cmd", server, "--out", str(lock)])) == 0
    )
    assert [t["name"] for t in json.loads(lock.read_text())["tools"]] == [
        "close_ticket",
        "create_ticket",
    ]
    assert (
        cli._cmd_tools(
            parse(["tools", "diff", "--lock", str(lock), "--mcp-cmd", server, "--check"])
        )
        == 0
    )
    assert "No drift" in recorder.export_text()

    # A source is required, and only one.
    assert cli._cmd_tools(parse(["tools", "snapshot", "--out", str(lock)])) == 2
    both = ["tools", "diff", "--lock", str(lock), "--mcp-cmd", server, "--new", str(lock)]
    assert cli._cmd_tools(parse(both)) == 2
    assert "exactly one tool source" in recorder.export_text()
