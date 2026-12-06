"""Fetch the live tool list from a running MCP server.

Speaks just enough of the Model Context Protocol to ask a server for its tools:
``initialize``, the ``initialized`` notification, then ``tools/list`` (following
``nextCursor``). Works over stdio (a local server command) and over HTTP.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-06-18"
_CLIENT = {"name": "depfix", "version": "1"}
_MAX_PAGES = 50


class McpError(RuntimeError):
    """The server could not be reached or answered with an error."""


def _initialize_params() -> dict[str, Any]:
    return {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": _CLIENT}


def _result(message: dict[str, Any], what: str) -> dict[str, Any]:
    if "error" in message:
        raise McpError(f"{what} failed: {message['error'].get('message', message['error'])}")
    return message.get("result") or {}


def fetch_tools_stdio(command: str, *, timeout: float = 30.0) -> list[dict[str, Any]]:
    """Start ``command`` as an MCP server on stdio and return its tool definitions."""
    try:
        proc = subprocess.Popen(
            shlex.split(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
    except OSError as exc:
        raise McpError(f"could not start the MCP server: {exc}") from exc
    killer = threading.Timer(timeout, proc.kill)
    killer.start()
    stdin, stdout = proc.stdin, proc.stdout
    assert stdin is not None and stdout is not None
    next_id = 0

    def send(method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> int:
        nonlocal next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notify:
            next_id += 1
            message["id"] = next_id
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()
        return next_id

    def receive(request_id: int, what: str) -> dict[str, Any]:
        for line in stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue  # servers sometimes print log lines on stdout
            if isinstance(message, dict) and message.get("id") == request_id:
                return _result(message, what)
        raise McpError(f"the MCP server closed or timed out before answering {what}")

    try:
        receive(send("initialize", _initialize_params()), "initialize")
        send("notifications/initialized", notify=True)
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(_MAX_PAGES):
            page = receive(send("tools/list", {"cursor": cursor} if cursor else {}), "tools/list")
            tools.extend(page.get("tools") or [])
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
        raise McpError("the MCP server keeps returning more pages of tools")
    except BrokenPipeError as exc:
        raise McpError("the MCP server exited before answering") from exc
    finally:
        killer.cancel()
        proc.kill()
        proc.wait()


def _http_message(response: httpx.Response, request_id: int) -> dict[str, Any]:
    """The JSON-RPC reply, whether the server answered with JSON or an event stream."""
    if "text/event-stream" in response.headers.get("content-type", ""):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                try:
                    message = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
        raise McpError("the MCP server's event stream held no reply")
    try:
        message = response.json()
    except ValueError as exc:
        raise McpError("the MCP server did not answer with JSON") from exc
    if not isinstance(message, dict):
        raise McpError("the MCP server answered with an unexpected shape")
    return message


def fetch_tools_http(
    url: str, *, token: str | None = None, timeout: float = 30.0, client: httpx.Client | None = None
) -> list[dict[str, Any]]:
    """Ask an MCP server at ``url`` (streamable HTTP) for its tool definitions."""
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    owned = client is None
    http = client or httpx.Client(timeout=timeout)
    next_id = 0

    def call(
        method: str, params: dict[str, Any] | None, what: str, *, notify: bool = False
    ) -> dict[str, Any]:
        nonlocal next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notify:
            next_id += 1
            message["id"] = next_id
        try:
            response = http.post(url, headers=headers, json=message)
        except httpx.HTTPError as exc:
            raise McpError(f"could not reach the MCP server: {exc}") from exc
        if response.status_code >= 400:
            raise McpError(f"{what} failed: HTTP {response.status_code}")
        session = response.headers.get("mcp-session-id")
        if session:
            headers["Mcp-Session-Id"] = session
        return {} if notify else _result(_http_message(response, next_id), what)

    try:
        call("initialize", _initialize_params(), "initialize")
        call("notifications/initialized", None, "initialized", notify=True)
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(_MAX_PAGES):
            page = call("tools/list", {"cursor": cursor} if cursor else {}, "tools/list")
            tools.extend(page.get("tools") or [])
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
        raise McpError("the MCP server keeps returning more pages of tools")
    finally:
        if owned:
            http.close()
