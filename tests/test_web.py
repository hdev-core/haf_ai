"""HTTP mode: /health, /version, the per-client rate limit and the Host allow-list."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from haf_ai.server import build_server
from haf_ai.upstream import Upstreams
from haf_ai.web import MAX_BODY_BYTES, RateLimiter, RateLimitMiddleware, bucket_key, http_app

from .conftest import ROOT, FakeNode, settings

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def make_client(node: FakeNode, *, peer: str = "203.0.113.5", bind: str = "0.0.0.0", **overrides: Any) -> TestClient:
    s = settings(**overrides)
    server = build_server(s, Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(node.handler))))
    return TestClient(http_app(server, s, bind), client=(peer, 50000))


def call(client: TestClient, request_id: int, headers: dict[str, str] | None = None) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "get_discussion", "arguments": {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 1}},
    }
    resp = client.post("/mcp", json=body, headers={**HEADERS, **(headers or {})})
    assert resp.status_code == 200, resp.text
    return resp.json()


def is_rate_limited(reply: dict[str, Any]) -> bool:
    result = reply.get("result") or {}
    return bool(result.get("isError")) and result["structuredContent"]["error"]["code"] == "rate_limited"


def test_health_and_version(monkeypatch) -> None:
    monkeypatch.setenv("HAF_AI_GIT_HASH", "0123abcd")
    with make_client(FakeNode()) as client:
        health = client.get("/health")
        version = client.get("/version")
    assert health.status_code == 200 and health.json()["status"] == "ok"
    assert version.json() == "0123abcd"


def test_tool_calls_are_limited_per_client() -> None:
    with make_client(FakeNode(), rate_limit_per_min=2) as client:
        replies = [call(client, i) for i in range(3)]
    assert [is_rate_limited(r) for r in replies] == [False, False, True]
    error = replies[2]["result"]["structuredContent"]["error"]
    assert error["retry_after_s"] >= 1 and replies[2]["id"] == 2


def test_only_tool_calls_are_charged() -> None:
    with make_client(FakeNode(), rate_limit_per_min=1) as client:
        for i in range(3):
            listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": i, "method": "tools/list"}, headers=HEADERS)
            assert listed.status_code == 200 and "tools" in listed.json()["result"]
        assert not is_rate_limited(call(client, 9))


def test_a_trusted_proxy_passes_the_client_address() -> None:
    with make_client(FakeNode(), peer="10.0.0.2", rate_limit_per_min=1, trusted_proxies=("10.0.0.2",)) as client:
        a1 = call(client, 1, {"X-Real-IP": "198.51.100.1"})
        a2 = call(client, 2, {"X-Real-IP": "198.51.100.1"})
        b1 = call(client, 3, {"X-Real-IP": "198.51.100.2"})
        # No (or no valid) header from the proxy: one shared bucket, not the proxy's own and not
        # unmetered.
        none = [call(client, 10), call(client, 11, {"X-Real-IP": "not-an-address"})]
    assert not is_rate_limited(a1) and is_rate_limited(a2) and not is_rate_limited(b1)
    assert [is_rate_limited(r) for r in none] == [False, True]


def test_trusted_proxies_may_be_a_cidr_range() -> None:
    with make_client(FakeNode(), peer="172.18.0.7", rate_limit_per_min=1, trusted_proxies=("172.18.0.0/16",)) as client:
        first = call(client, 1, {"X-Real-IP": "198.51.100.1"})
        other = call(client, 2, {"X-Real-IP": "198.51.100.2"})
    assert not is_rate_limited(first) and not is_rate_limited(other)


def test_an_untrusted_peer_cannot_choose_its_address() -> None:
    with make_client(FakeNode(), rate_limit_per_min=1) as client:
        first = call(client, 1, {"X-Real-IP": "198.51.100.1"})
        second = call(client, 2, {"X-Real-IP": "198.51.100.2"})
    assert not is_rate_limited(first) and is_rate_limited(second)


def test_the_limiter_failing_serves_unmetered(monkeypatch) -> None:
    def broken(self: RateLimiter, client: str) -> float:
        raise RuntimeError("store down")

    monkeypatch.setattr(RateLimiter, "take", broken)
    with make_client(FakeNode(), rate_limit_per_min=1) as client:
        replies = [call(client, i) for i in range(3)]
    assert not any(is_rate_limited(r) for r in replies)
    assert all(not r["result"].get("isError") for r in replies)


@pytest.mark.parametrize(("host", "allowed"), [("haf-ai.example", True), ("evil.example", False)])
def test_host_allow_list(host: str, allowed: bool) -> None:
    with make_client(FakeNode(), allowed_hosts=("haf-ai.example",)) as client:
        resp = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={**HEADERS, "Host": host}
        )
    assert (resp.status_code == 200) is allowed


def test_rate_limiter_refills_over_time() -> None:
    now = [0.0]
    limiter = RateLimiter(per_min=60, clock=lambda: now[0])
    assert all(limiter.take("a") == 0 for _ in range(60))
    assert limiter.take("a") > 0
    now[0] += 1.0
    assert limiter.take("a") == 0


def test_trusted_proxies_may_be_a_host_name() -> None:
    with make_client(FakeNode(), peer="127.0.0.1", rate_limit_per_min=1, trusted_proxies=("localhost",)) as client:
        first = call(client, 1, {"X-Real-IP": "198.51.100.1"})
        other = call(client, 2, {"X-Real-IP": "198.51.100.2"})
    assert not is_rate_limited(first) and not is_rate_limited(other)


def test_ipv6_clients_share_a_bucket_per_64() -> None:
    assert bucket_key("2001:db8:1:2::1") == bucket_key("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert bucket_key("2001:db8:1:3::1") != bucket_key("2001:db8:1:2::1")
    assert bucket_key("::ffff:198.51.100.1") == "198.51.100.1"
    assert bucket_key("198.51.100.1\n") == "198.51.100.1" and bucket_key("x") is None


@pytest.mark.parametrize("declared", [True, False])
def test_oversized_bodies_are_refused(declared: bool) -> None:
    big = b'{"jsonrpc":"2.0","id":1,"method":"tools/list","pad":"' + b"x" * MAX_BODY_BYTES + b'"}'
    with make_client(FakeNode(), rate_limit_per_min=0) as client:
        if declared:
            resp = client.post("/mcp", content=big, headers=HEADERS)
        else:  # chunked, no Content-Length
            resp = client.post("/mcp", content=iter([big[:1000], big[1000:]]), headers=HEADERS)
    assert resp.status_code == 413


def test_a_deeply_nested_body_does_not_break_the_limiter() -> None:
    with make_client(FakeNode(), rate_limit_per_min=1) as client:
        resp = client.post("/mcp", content=b"[" * 50_000 + b"]" * 50_000, headers=HEADERS)
    assert resp.status_code < 500


def test_allowed_hosts_star_turns_the_host_check_off() -> None:
    with make_client(FakeNode(), allowed_hosts=("*",)) as client:
        resp = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={**HEADERS, "Host": "any.example"}
        )
    assert resp.status_code == 200


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.mark.parametrize("hosts", [("*",), (), ("api.example.org", "*")])
@pytest.mark.parametrize(
    ("origins", "origin", "status"),
    [
        ((), None, 200),  # agents and servers send no Origin
        ((), "https://evil.example", 403),
        (("https://api.example.org",), "https://api.example.org", 200),
        (("https://api.example.org",), "https://evil.example", 403),
        (("*",), "https://evil.example", 200),  # the operator's explicit opt-out
        (("https://api.example.org", "*"), "https://evil.example", 200),
    ],
)
def test_origin_is_checked_whatever_the_host_setting(
    hosts: tuple[str, ...], origins: tuple[str, ...], origin: str | None, status: int
) -> None:
    # `*` (or no list) turns off the Host check only: a web page on another site must not be
    # able to call the tools through its visitors' browsers.
    headers = {**HEADERS, "Host": "any.example", **({"Origin": origin} if origin else {})}
    with make_client(FakeNode(), allowed_hosts=hosts, allowed_origins=origins) as client:
        resp = client.post("/mcp", json=LIST, headers=headers)
    assert resp.status_code == status


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Origin": "https://evil.example"}, 403),
        ({"Content-Type": "text/plain"}, 400),  # a form post or sendBeacon: no preflight
        ({"Host": "evil.example"}, 421),
    ],
)
@pytest.mark.parametrize(
    "params",
    [
        {"name": "get_discussion", "arguments": {"author": ROOT[0], "permlink": ROOT[1]}},
        {"name": "search_posts", "arguments": {"query": "hive"}},  # the search bucket too
    ],
)
def test_refused_requests_cost_no_tokens(headers: dict[str, str], status: int, params: dict[str, Any]) -> None:
    # A web page whose visitors post to /mcp must not empty the bucket of the agents sharing
    # their address, nor the global one.
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params})
    good = {**HEADERS, "Host": "api.example.org"}
    with make_client(
        FakeNode(),
        rate_limit_per_min=1,
        global_rate_limit_per_min=1,
        search_rate_limit_per_min=1,
        allowed_hosts=("api.example.org",),
    ) as client:
        refused = [client.post("/mcp", content=body, headers={**good, **headers}) for _ in range(3)]
        served = client.post("/mcp", content=body, headers=good).json()
    assert [r.status_code for r in refused] == [status] * 3
    assert not is_rate_limited(served)


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_origin_is_checked_on_every_method(method: str) -> None:
    with make_client(FakeNode(), allowed_hosts=("*",)) as client:
        refused = client.request(method, "/mcp", headers={**HEADERS, "Origin": "https://evil.example"})
        allowed = client.request(method, "/mcp", headers=HEADERS)
    assert refused.status_code == 403 and allowed.status_code != 403


@pytest.mark.parametrize(
    ("hosts", "headers", "status"),
    [
        ((), {"Host": "127.0.0.1:8000"}, 200),
        ((), {"Host": "127.0.0.1:8000", "Origin": "http://localhost:3000"}, 200),
        ((), {"Host": "evil.example"}, 421),
        ((), {"Host": "127.0.0.1:8000", "Origin": "https://evil.example"}, 403),
        (("*",), {"Host": "evil.example", "Origin": "http://localhost:3000"}, 200),
    ],
)
def test_a_loopback_bind_fills_each_empty_list(hosts: tuple[str, ...], headers: dict[str, str], status: int) -> None:
    with make_client(FakeNode(), peer="127.0.0.1", bind="127.0.0.1", allowed_hosts=hosts) as client:
        resp = client.post("/mcp", json=LIST, headers={**HEADERS, **headers})
    assert resp.status_code == status


def test_idle_buckets_are_pruned(monkeypatch) -> None:
    monkeypatch.setattr("haf_ai.web.MAX_BUCKETS", 4)
    now = [0.0]
    limiter = RateLimiter(per_min=10, clock=lambda: now[0])
    for i in range(4):
        limiter.take(f"old{i}")
    now[0] += 61
    limiter.take("new")
    assert set(limiter._buckets) == {"new"}


def test_a_declared_oversized_body_is_refused_unread() -> None:
    sent: list[dict[str, Any]] = []

    async def app(scope, receive, send) -> None:
        raise AssertionError("the app must not be reached")

    async def receive() -> dict[str, Any]:
        raise AssertionError("the body must not be read")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "method": "POST", "client": ("203.0.113.5", 1),
        "headers": [(b"content-length", str(MAX_BODY_BYTES + 1).encode())],
    }
    asyncio.run(RateLimitMiddleware(app, RateLimiter(60), ())(scope, receive, send))
    assert sent[0]["status"] == 413


MODERN = {
    **HEADERS,
    "MCP-Protocol-Version": "2026-07-28",
    "Mcp-Method": "tools/call",
    "Mcp-Name": "get_discussion",
}


@pytest.mark.parametrize("hang_up", [True, False])
async def test_a_call_stops_when_its_client_disconnects(hang_up: bool) -> None:
    # The handler is cancelled, so its upstream fetch and its slots are given back, instead of
    # running to the end for nobody.
    fetching, fetch_cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_node(_request: httpx.Request) -> httpx.Response:
        fetching.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            fetch_cancelled.set()
            raise
        return httpx.Response(500)

    s = settings()
    server = build_server(s, Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(slow_node))))
    app = http_app(server, s, "0.0.0.0")
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
    arguments = {"author": ROOT[0], "permlink": ROOT[1]}
    params = {"name": "get_discussion", "arguments": arguments, "_meta": meta}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}).encode()
    gone = asyncio.Event()
    inbox = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if inbox:
            return inbox.pop(0)
        await gone.wait()
        return {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp",
        "root_path": "", "query_string": b"", "server": ("testserver", 80), "client": ("203.0.113.5", 50000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in {**MODERN, "Host": "testserver"}.items()],
    }
    async with server.session_manager.run():
        call = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(fetching.wait(), 5)
        if hang_up:
            gone.set()
        else:
            release.set()
        await asyncio.wait_for(call, 5)
    assert fetch_cancelled.is_set() == hang_up
