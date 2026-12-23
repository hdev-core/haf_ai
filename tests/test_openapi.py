"""GET / (the OpenAPI document haf_api_node's Swagger UI and /status-api read) and the
module's labels and agent check that put HAF AI on /status-api."""

from __future__ import annotations

import http.server
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from starlette.testclient import TestClient

from haf_ai.server import build_server
from haf_ai.web import http_app

from .conftest import FakeNode, settings
from .test_web import HEADERS, make_client

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "haf_api_node"
TOOLS = {
    "resolve_url",
    "get_discussion",
    "get_posts",
    "get_ranked_posts",
    "similar_posts",
    "search_posts",
    "node_status",
}


def spec() -> dict[str, Any]:
    reply = make_client(FakeNode()).get("/")
    assert reply.status_code == 200
    assert reply.headers["content-type"] == "application/json"
    document: dict[str, Any] = reply.json()
    return document


def examples(document: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = document["paths"]["/mcp"]["post"]["requestBody"]["content"]["application/json"]["examples"]
    return found


def test_the_document_covers_the_endpoint_and_every_tool(monkeypatch) -> None:
    monkeypatch.setenv("HAF_AI_GIT_HASH", "0a1b2c3d")
    document = spec()
    assert document["openapi"] == "3.1.0"
    assert document["info"]["x-git-hash"] == "0a1b2c3d"
    assert set(document["paths"]) == {"/mcp", "/health", "/version"}
    # On the node Swagger UI must send its requests under the module's route.
    assert document["servers"][0]["url"] == "/haf-ai-api"
    assert set(examples(document)) == TOOLS | {"tools_list"}
    schemas = document["components"]["schemas"]
    assert {f"{name}_arguments" for name in TOOLS} <= set(schemas)
    for name in TOOLS:
        assert f"`{name}`" in document["info"]["description"]


def test_every_example_is_a_valid_call_of_its_tool() -> None:
    document = spec()
    schemas = document["components"]["schemas"]
    for name in TOOLS:
        message = examples(document)[name]["value"]
        assert message["method"] == "tools/call"
        assert message["params"]["name"] == name
        jsonschema.validate(message["params"]["arguments"], schemas[f"{name}_arguments"])


def test_the_tools_list_example_is_answered_as_sent() -> None:
    document = spec()
    headers = {**HEADERS, "MCP-Protocol-Version": "2025-06-18"}
    with make_client(FakeNode()) as test_client:
        reply = test_client.post("/mcp", json=examples(document)["tools_list"]["value"], headers=headers)
    assert reply.status_code == 200
    assert {tool["name"] for tool in reply.json()["result"]["tools"]} == TOOLS


def test_an_example_call_reaches_the_tool() -> None:
    # The get_discussion example sent through the app, with the recorded node behind it: the
    # document's arguments are accepted by the tool itself, not only by its schema.
    with make_client(FakeNode()) as test_client:
        document = test_client.get("/").json()
        reply = test_client.post("/mcp", json=examples(document)["get_discussion"]["value"], headers=HEADERS)
    assert reply.status_code == 200
    result = reply.json()["result"]
    # The fixture node holds other posts, so the lookup misses; a bad argument shape would
    # answer invalid_argument before any lookup.
    assert result["structuredContent"]["error"]["code"] == "not_found", result


def test_the_document_is_built_once() -> None:
    s = settings()
    server = build_server(s)
    calls = 0
    real = server.list_tools

    async def counting() -> Any:
        nonlocal calls
        calls += 1
        return await real()

    server.list_tools = counting  # type: ignore[method-assign]
    test_client = TestClient(http_app(server, s, "0.0.0.0"))
    first = test_client.get("/").content
    assert test_client.get("/").content == first
    assert calls == 1


def test_the_module_labels_put_haf_ai_on_status_api() -> None:
    module = (DEPLOY / "haf_ai.yaml").read_text(encoding="utf-8")
    assert '- "io.hive.swagger.url=/haf-ai-api/"' in module
    assert '- "io.hive.swagger.name=HAF AI (MCP)"' in module
    assert '- "io.hive.healthcheck.port=7021"' in module
    readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
    assert "nc -lk -p 7021 -e /checks/haf_ai.sh &" in readme
    assert "COPY checks/haf_ai.sh /checks/haf_ai.sh" in readme


def _git_mode(path: Path) -> str:
    out = subprocess.run(
        ["git", "ls-files", "-s", str(path)], capture_output=True, text=True, check=True, cwd=path.parent
    ).stdout
    return out.split()[0] if out else ""


def test_the_agent_check_is_executable_in_git() -> None:
    assert _git_mode(DEPLOY / "healthchecks" / "haf_ai.sh") == "100755"


class _Health(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        self.send_response(self.status if self.path == "/health" else 404)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, *_args: Any) -> None:
        pass


def _run_check(url: str) -> subprocess.CompletedProcess[str]:
    script = DEPLOY / "healthchecks" / "haf_ai.sh"
    env = {**os.environ, "HAF_AI_HEALTH_URL": url, "HAF_AI_HEALTH_TIMEOUT": "2"}
    return subprocess.run(["sh", str(script)], capture_output=True, text=True, env=env, timeout=20)


@pytest.mark.skipif(shutil.which("sh") is None or shutil.which("wget") is None, reason="needs sh and wget")
@pytest.mark.parametrize(("status", "reply", "code"), [(200, "up", 0), (503, "down #haf_ai", 10)])
def test_the_agent_check_replies_as_status_api_reads_it(status: int, reply: str, code: int) -> None:
    handler = type("Handler", (_Health,), {"status": status})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = _run_check(f"http://127.0.0.1:{server.server_address[1]}/health")
    finally:
        server.shutdown()
    # status-api: healthy when the reply starts with "up".
    assert done.stdout.strip().startswith(reply)
    assert done.returncode == code


@pytest.mark.skipif(shutil.which("sh") is None or shutil.which("wget") is None, reason="needs sh and wget")
def test_the_agent_check_is_down_when_nothing_listens() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    done = _run_check(f"http://127.0.0.1:{port}/health")
    assert done.stdout.strip().startswith("down #haf_ai")
    assert done.returncode == 10


def test_the_check_script_is_stored_with_unix_line_endings() -> None:
    # A CRLF script fails in the Alpine image ("not found" on the shebang line). The blob in
    # git is what a checkout on the node gets (.gitattributes eol=lf).
    blob = subprocess.run(
        ["git", "show", ":deploy/haf_api_node/healthchecks/haf_ai.sh"],
        capture_output=True, check=True, cwd=DEPLOY,
    ).stdout
    assert blob.startswith(b"#! /bin/sh\n")
    assert b"\r" not in blob
