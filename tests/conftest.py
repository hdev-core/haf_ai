from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from haf_ai.config import Settings
from haf_ai.server import build_server
from haf_ai.upstream import Upstreams

FIXTURES = Path(__file__).parent / "fixtures"
NODE = "https://node.test"
ROOT = ("blocktrades", "haf-api-stack-1-28-8-release-notes-changes-since-1-28-6")
REPLY = ("bilpcoinbpc", "tmozlv")


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def settings(**overrides: Any) -> Settings:
    base = dict(
        node_url=NODE,
        hivemind_url=NODE,
        hivesense_url=f"{NODE}/hivesense-api",
        frontend_url="https://hive.blog",
        observer="",
        timeout_s=5.0,
    )
    base.update(overrides)
    return Settings(**base)


class FakeNode:
    """Serves the recorded testapi responses; behaviour switches simulate outages."""

    def __init__(self) -> None:
        self.discussion = load("get_discussion.json")
        self.root_post = load("get_post.json")
        self.missing = load("get_post_missing.json")
        self.hivesense_rows = {
            (r["author"], r["permlink"]): r for r in load("hivesense_by_ids.json") if r
        }
        self.hivesense_down = False
        # A 200 that is not JSON (an HTML error page from a proxy in front of HiveSense).
        self.hivesense_garbage = False
        # Ids HiveSense should answer null for, to exercise the hivemind fill-in.
        self.hivesense_hide: set[tuple[str, str]] = set()
        self.hivemind_gateway_down = False
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hivesense-api/posts/by-ids":
            self.calls.append("hivesense.by_ids")
            if self.hivesense_down:
                return httpx.Response(503, text="down")
            if self.hivesense_garbage:
                return httpx.Response(200, text="<html>bad gateway</html>")
            body = json.loads(request.content)
            keys = [(p["author"], p["permlink"]) for p in body["posts"]]
            rows = [None if k in self.hivesense_hide else self.hivesense_rows.get(k) for k in keys]
            return httpx.Response(200, json=rows)

        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        self.calls.append(method)
        if self.hivemind_gateway_down:
            return httpx.Response(
                200,
                json={"error": {"code": -32602, "message": "Unable to parse endpoint data."}, "id": body["id"]},
            )
        key = (params["author"], params["permlink"])
        if method == "bridge.get_discussion":
            if key == ROOT:
                return httpx.Response(200, json=self.discussion)
            return httpx.Response(200, json=self.missing)
        if method == "bridge.get_post":
            if key == ROOT:
                return httpx.Response(200, json=self.root_post)
            post = self.discussion["result"].get(f"{key[0]}/{key[1]}")
            if post:
                return httpx.Response(200, json={"jsonrpc": "2.0", "result": post, "id": body["id"]})
            return httpx.Response(200, json=self.missing)
        return httpx.Response(200, json={"error": {"message": f"unknown method {method}"}, "id": body["id"]})


@pytest.fixture
def node() -> FakeNode:
    return FakeNode()


@pytest.fixture
def make_server(node: FakeNode) -> Callable[..., Any]:
    def _make(**overrides: Any):
        s = settings(**overrides)
        client = httpx.AsyncClient(transport=httpx.MockTransport(node.handler))
        return build_server(s, Upstreams(s, client))

    return _make
