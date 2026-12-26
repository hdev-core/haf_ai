"""HTTP mode: the MCP endpoint at /mcp, /health, /version, the OpenAPI document at /, the
citation resolver at /go/@author/permlink (citations.py), and the per-client rate limit.

The limit is per client IP for everyone, as on the rest of the node (plan Appendix B, "Safety
and identity"). The client IP is the X-Real-IP header the node's Caddy sets, trusted only from
the configured proxies; otherwise the peer address. An IPv6 client is limited per /64, the
block one host is usually given.
- If the limiter itself fails, the request is served unmetered and the failure is logged
  (haf_fyp's rule).
- Requests from a trusted proxy without a valid header share one bucket (logged once): they
  cannot be told apart, and serving them unmetered would let anything behind the proxy that
  drops the header skip the limit.
Only tools/call requests are charged, the HiveSense tools (SEARCH_TOOLS) also against their own
stricter per-client limit; the bucket is also the client the search controls count
(controls.CLIENT). The global limit keeps a reserve for light clients: a few busy addresses
cannot use it all up for everyone (GLOBAL_RESERVE_SHARE, RecentCalls). An exhausted bucket
answers a tool result with the `rate_limited` code, not an HTTP error, so the agent can read it.
Every POST body is capped at MAX_BODY_BYTES: a tool call is a few hundred bytes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import socket
import time
from collections.abc import Callable
from typing import Any

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .citations import CLIENT_TAG, READER, Resolver, classify, client_tag, destination
from .config import Settings
from .controls import CLIENT, quorum_key
from .openapi import build_spec, encode
from .usage import USAGE_ATTR, Usage, outcome

log = logging.getLogger("haf_ai.web")

MAX_BUCKETS = 50_000
MAX_BODY_BYTES = 64 * 1024
# How long a trusted proxy's resolved host name is used before it is looked up again (a
# recreated HAProxy container gets a new address), and how often a private peer missing from
# the list may force an early lookup.
RESOLVE_TTL_S = 60.0
RESOLVE_MISS_S = 5.0
# How long a request body may take to arrive.
BODY_TIMEOUT_S = 10.0
GLOBAL_BUCKET = "*"
# Each asks HiveSense for a vector search on the database shared with live human search.
SEARCH_TOOLS = frozenset({"search_posts", "similar_posts"})
# The last share of the global bucket is kept for light clients: ten addresses at the per-client
# limit use 600 calls a minute, the whole default global limit, and would otherwise lock every
# other client out. A client is light while its recent rate of tool calls (RecentCalls, every
# call counted, refused ones too; IPv6 per /48) is at most LIGHT_CALLS_PER_MIN, whatever the
# per-client limit.
GLOBAL_RESERVE_SHARE = 0.2
LIGHT_CALLS_PER_MIN = 15.0
RECENT_CALLS_WINDOW_S = 60.0
# The bucket shared by trusted-proxy requests without a valid X-Real-IP.
NO_HEADER_BUCKET = "trusted-proxy-without-x-real-ip"
# The resolver's answers are never cached: a cached redirect is a click nobody counts.
NO_STORE = {"cache-control": "no-store", "x-robots-tag": "noindex"}

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class RateLimiter:
    """A token bucket per client: `per_min` calls per minute, refilled continuously."""

    def __init__(self, per_min: int, clock: Any = time.monotonic) -> None:
        self.per_min = per_min
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}

    def _level(self, client: str, now: float) -> float:
        tokens, last = self._buckets.get(client, (float(self.per_min), now))
        return min(float(self.per_min), tokens + (now - last) * self.per_min / 60.0)

    def take(self, client: str, reserve: float = 0.0) -> float:
        """0 if the call may go ahead, else the seconds until it could. `reserve`: tokens the
        call must leave in the bucket."""
        now = self._clock()
        rate = self.per_min / 60.0
        tokens = self._level(client, now)
        if tokens >= 1 + reserve:
            self._buckets[client] = (tokens - 1, now)
            self._prune()
            return 0.0
        self._buckets[client] = (tokens, now)
        return (1 + reserve - tokens) / rate

    def _prune(self) -> None:
        if len(self._buckets) <= MAX_BUCKETS:
            return
        # A bucket idle for a minute has refilled: it carries no state worth keeping.
        now = self._clock()
        for key in [k for k, (_, last) in self._buckets.items() if now - last >= 60]:
            del self._buckets[key]
        # Still too many (a flood of fresh addresses): drop the least recently charged half.
        if len(self._buckets) > MAX_BUCKETS:
            for key in sorted(self._buckets, key=lambda k: self._buckets[k][1])[: MAX_BUCKETS // 2]:
                del self._buckets[key]


class RecentCalls:
    """Each client's recent call rate: a count that decays with a RECENT_CALLS_WINDOW_S time
    constant, so a client calling n times a minute settles at about n. Unlike a token bucket's
    level it does not read as idle for a client pacing itself just under its limit."""

    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._counts: dict[str, tuple[float, float]] = {}

    def _decayed(self, key: str, now: float) -> float:
        count, last = self._counts.get(key, (0.0, now))
        return count * math.exp(-(now - last) / RECENT_CALLS_WINDOW_S)

    def add(self, client: str) -> float:
        """Count a call; returns the client's rate including it, in calls per minute."""
        key, now = quorum_key(client), self._clock()
        count = self._decayed(key, now) + 1.0
        self._counts[key] = (count, now)
        if len(self._counts) > MAX_BUCKETS:
            self._prune(now)
        return count * 60.0 / RECENT_CALLS_WINDOW_S

    def _prune(self, now: float) -> None:
        for key in [k for k in self._counts if self._decayed(k, now) < 1.0]:
            del self._counts[key]
        if len(self._counts) > MAX_BUCKETS:
            for key in sorted(self._counts, key=lambda k: self._counts[k][1])[: MAX_BUCKETS // 2]:
                del self._counts[key]


class TrustedProxies:
    """The configured proxies: addresses, CIDR ranges or host names (`haproxy`, resolved and
    looked up again after RESOLVE_TTL_S). In the node's compose stack the peer is the HAProxy
    container, whose address changes when it is recreated."""

    def __init__(self, entries: tuple[str, ...], clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._networks: list[Network] = []
        self._hosts: list[str] = []
        for entry in entries:
            try:
                self._networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                self._hosts.append(entry)
        self._resolved: list[Network] = []
        self._resolved_at: float | None = None

    async def _resolve(self) -> None:
        loop = asyncio.get_running_loop()
        resolved: list[Network] = []
        for host in self._hosts:
            try:
                infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            except OSError as exc:
                log.warning("trusted proxy %r does not resolve: %s", host, exc)
                return  # keep the last good answer; a failed lookup is not cached
            resolved += [ipaddress.ip_network(str(info[4][0]).split("%")[0]) for info in infos]
        self._resolved, self._resolved_at = resolved, self._clock()

    def _age(self) -> float:
        return float("inf") if self._resolved_at is None else self._clock() - self._resolved_at

    async def contains(self, peer: str) -> bool:
        address = _address(peer)
        if address is None:
            return False
        if any(address in network for network in self._networks):
            return True
        if not self._hosts:
            return False
        if self._age() >= RESOLVE_TTL_S:
            await self._resolve()
        if any(address in network for network in self._resolved):
            return True
        # A private peer that is not in the list may be the proxy, recreated with a new
        # address: look again, at most every RESOLVE_MISS_S.
        if address.is_private and self._age() >= RESOLVE_MISS_S:
            await self._resolve()
            return any(address in network for network in self._resolved)
        return False


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def bucket_key(text: str) -> str | None:
    """The rate-limit bucket of an address: itself for IPv4, its /64 for IPv6; None if `text`
    is not an address."""
    address = _address(text)
    if address is None:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


async def client_bucket(scope: Scope, trusted: TrustedProxies) -> str:
    """The bucket a request is charged to."""
    peer = str((scope.get("client") or ("unknown", 0))[0])
    if not await trusted.contains(peer):
        return bucket_key(peer) or peer
    for name, value in scope.get("headers", []):
        if name == b"x-real-ip":
            key = bucket_key(value.decode("latin-1"))
            if key:
                return key
    return NO_HEADER_BUCKET


def _rate_limited_reply(request_id: Any, retry_after_s: float, what: str = "tool calls") -> bytes:
    retry = max(1, int(retry_after_s + 0.999))
    error = {"code": "rate_limited", "message": f"too many {what} from this client", "retry_after_s": retry}
    result = {
        "content": [{"type": "text", "text": f"rate_limited: retry after {retry} s"}],
        "structuredContent": {"error": error},
        "isError": True,
    }
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()


async def _send_json(send: Send, status: int, payload: bytes) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
    })
    await send({"type": "http.response.body", "body": payload})


_TOO_LARGE = json.dumps({"error": f"request body larger than {MAX_BODY_BYTES} bytes"}).encode()
_SLOW_BODY = json.dumps({"error": f"request body not received within {BODY_TIMEOUT_S:g} s"}).encode()


class _Reply:
    """Passes a reply on unchanged, keeping its status and body to tell the call's outcome."""

    def __init__(self, send: Send) -> None:
        self._send, self.status, self.done = send, 0, False
        self._chunks: list[bytes] = []

    async def send(self, message: Message) -> None:
        await self._send(message)
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self._chunks.append(message.get("body", b""))
            self.done = not message.get("more_body")

    def body(self) -> bytes:
        return b"".join(self._chunks)


class RateLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        limiter: RateLimiter,
        trusted: tuple[str, ...],
        global_limiter: RateLimiter | None = None,
        search_limiter: RateLimiter | None = None,
        security: TransportSecuritySettings | None = None,
        usage: Usage | None = None,
    ) -> None:
        self.app = app
        self.usage = usage
        # The MCP layer's own header checks (Host, Origin, Content-Type prefix), run here first
        # so that a request they refuse costs no tokens: a web page whose visitors' browsers post
        # to /mcp must not empty their buckets (or the global one) for the agents sharing them.
        # Its later refusals (strict Content-Type 415, Accept 406) still cost one, as a valid
        # call does; a cross-site browser request never gets that far. Runs on every POST: the
        # only POST route is /mcp, others answer 400/403/421 here instead of 404/405.
        self.security = TransportSecurityMiddleware(security) if security is not None else None
        self.limiter = limiter
        self.global_limiter = global_limiter
        self.search_limiter = search_limiter
        self.recent = RecentCalls()
        self.trusted = TrustedProxies(trusted)
        self._warned_no_header = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        if self.security is not None:
            refusal = await self.security.validate_request(Request(scope), is_post=True)
            if refusal is not None:
                await refusal(scope, receive, send)
                return

        for name, value in scope.get("headers", []):
            if name == b"content-length" and (not value.isdigit() or int(value) > MAX_BODY_BYTES):
                await _send_json(send, 413, _TOO_LARGE)
                return
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_S):
                while True:
                    message = await receive()
                    body += message.get("body", b"")
                    if len(body) > MAX_BODY_BYTES:
                        await _send_json(send, 413, _TOO_LARGE)
                        return
                    if not message.get("more_body"):
                        break
        except TimeoutError:
            await _send_json(send, 408, _SLOW_BODY)
            return

        replayed = False

        async def replay() -> Message:
            # The buffered body once, then the real channel (a disconnect, for the app to see).
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        wait, what, request_id, bucket, tool = 0.0, "", None, None, ""
        try:
            wait, what, request_id, bucket, tool = await self._check(scope, bytes(body))
        except Exception:  # the limiter must never take the service down
            log.exception("rate limiter failed; serving unmetered")

        agent = next((v.decode("latin-1") for n, v in scope.get("headers", []) if n == b"user-agent"), "")
        # Usage metrics count tools/calls only (the bucket is set for those alone).
        counted = self.usage is not None and bucket is not None and not self.usage.ignored(agent)
        if wait > 0:
            await _send_json(send, 200, _rate_limited_reply(request_id, wait, what))
            if counted:
                self._count(bucket, agent, tool, lambda: "rate_limited")
            return
        reply = _Reply(send) if counted else None
        # The client tag the call's links carry (citations.py), from its User-Agent; set even when
        # the call is served unmetered.
        tag = CLIENT_TAG.set(client_tag(agent))
        token = CLIENT.set(bucket) if bucket is not None else None
        try:
            await self.app(scope, replay, reply.send if reply is not None else send)
        finally:
            CLIENT_TAG.reset(tag)
            if token is not None:
                CLIENT.reset(token)
            if reply is not None:
                done = reply
                # No complete reply: the call was cancelled (the client hung up) or failed.
                self._count(
                    bucket, agent, tool, lambda: outcome(done.status, done.body()) if done.done else "cancelled"
                )

    def _count(self, bucket: str | None, agent: str, tool: str, result: Callable[[], str]) -> None:
        """Counts the call once the reply is out; nothing here can fail or delay the call."""
        if self.usage is None:
            return
        try:
            self.usage.call(bucket, client_tag(agent), tool, result())
        except Exception:  # metrics must never fail a call
            log.exception("usage counting failed")

    async def _check(self, scope: Scope, body: bytes) -> tuple[float, str, Any, str | None, str]:
        """(seconds to wait, what ran out, the request id, the client's bucket, the tool's name);
        the bucket is None, and the name empty, for anything but a tools/call."""
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            return 0.0, "", None, None, ""  # not ours to judge; the MCP layer answers it
        if not isinstance(message, dict) or message.get("method") != "tools/call":
            return 0.0, "", None, None, ""
        bucket = await client_bucket(scope, self.trusted)
        if bucket == NO_HEADER_BUCKET and not self._warned_no_header:
            log.warning("a trusted proxy sent no valid X-Real-IP; such requests share one rate-limit bucket")
            self._warned_no_header = True
        params = message.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        tool = name if isinstance(name, str) else ""
        # A list or object name would raise in the set test and be served unmetered.
        search = isinstance(name, str) and name in SEARCH_TOOLS
        heavy = self.recent.add(bucket) > LIGHT_CALLS_PER_MIN
        checks = [(self.limiter, bucket, "tool calls")]
        if search and self.search_limiter is not None:
            checks.append((self.search_limiter, bucket, "searches"))
        if self.global_limiter is not None:
            checks.append((self.global_limiter, GLOBAL_BUCKET, "tool calls"))
        for limiter, key, what in checks:
            if limiter.per_min > 0:
                reserve = 0.0
                if limiter is self.global_limiter and heavy:
                    reserve = limiter.per_min * GLOBAL_RESERVE_SHARE
                wait = limiter.take(key, reserve)
                if wait:
                    return wait, what, message.get("id"), bucket, tool
        return 0.0, "", message.get("id"), bucket, tool


def git_hash() -> str:
    return os.environ.get("HAF_AI_GIT_HASH", "").strip() or "unspecified"


def add_routes(mcp: Any, settings: Settings, resolver: Resolver, usage: Usage | None = None) -> None:
    """/health (liveness only: an upstream being down does not make this container unable to
    serve, plan Appendix C), /version (the git hash, as the other HAF apps serve it), / (the
    OpenAPI document haf_api_node's Swagger UI and /status-api read, see openapi.py) and the
    citation resolver /go/@author/permlink (citations.py)."""
    spec: list[bytes] = []
    trusted = TrustedProxies(settings.trusted_proxies)
    warned_no_header = False

    async def go(request: Request) -> Response:
        nonlocal warned_no_header
        author, permlink = request.path_params["author"], request.path_params["permlink"]
        target = destination(settings.frontend_url, author, permlink)
        if target is None:
            return PlainTextResponse("not a Hive post link", status_code=404, headers=NO_STORE)
        # Counted only while the resolver is on, and only for links it signed; every valid id
        # redirects, so links handed out keep working after the resolver is turned off.
        if resolver.url:
            try:
                kind = classify(request.method, request.headers)
                client, sig = request.query_params.get("c", ""), request.query_params.get("s", "")
                if kind is not None and resolver.signed(author, permlink, client, sig):
                    bucket = await client_bucket(request.scope, trusted)
                    if bucket == NO_HEADER_BUCKET and not warned_no_header:
                        log.warning("a trusted proxy sent no valid X-Real-IP; all clicks count as one reader")
                        warned_no_header = True
                    counted = resolver.counter.record(bucket, author, permlink, client, kind)
                    agent = request.headers.get("user-agent", "")
                    if counted and kind == READER and usage is not None and not usage.ignored(agent):
                        usage.reader(bucket, client)
            except Exception:  # counting must never stop the redirect
                log.exception("click counting failed")
        return Response(status_code=302, headers={"location": target, **NO_STORE})

    # With and without a trailing slash: Starlette's own slash redirect would be built from the
    # Host header, as http, and without the gateway's /haf-ai-api prefix.
    for path in ("/go/@{author}/{permlink}", "/go/@{author}/{permlink}/"):
        mcp.custom_route(path, methods=["GET"], include_in_schema=False)(go)

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(_request: Request) -> Response:
        return JSONResponse({"status": "ok", "haf_ai_version": __version__, "git_hash": git_hash()})

    @mcp.custom_route("/version", methods=["GET"], include_in_schema=False)
    async def version(_request: Request) -> Response:
        return JSONResponse(git_hash())

    @mcp.custom_route("/", methods=["GET"], include_in_schema=False)
    async def openapi(_request: Request) -> Response:
        # Built on the first request: the tool list does not change once the server runs.
        if not spec:
            spec.append(encode(build_spec(await mcp.list_tools(), git_hash())))
        return Response(spec[0], media_type="application/json")


LOOPBACK_BINDS = ("127.0.0.1", "localhost", "::1")
# The SDK's own lists for a loopback bind, used when the operator sets none.
LOOPBACK_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
LOOPBACK_ORIGINS = ("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*")


def transport_security(settings: Settings, host: str) -> TransportSecuritySettings:
    """The MCP spec's DNS-rebinding rule, as two independent checks.

    Host: checked against HAF_AI_ALLOWED_HOSTS; `*` or an empty list turns it off (a proxy in
    front, such as the node's Caddy, admits only its own site names). Origin: checked against
    HAF_AI_ALLOWED_ORIGINS whenever a request carries one, so with an empty list every browser
    request is refused while agents and servers, which send no Origin, are not affected. Only
    a list containing `*` turns it off. Without the Origin check, any web page could spend the
    server's tool calls through its visitors' browsers. On a loopback bind, each empty list is
    replaced by the SDK's loopback list."""
    hosts, origins = settings.allowed_hosts, settings.allowed_origins
    if host in LOOPBACK_BINDS:
        hosts, origins = hosts or LOOPBACK_HOSTS, origins or LOOPBACK_ORIGINS
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        validate_host=bool(hosts) and "*" not in hosts,
        allowed_hosts=list(hosts),
        validate_origin="*" not in origins,
        allowed_origins=list(origins),
    )


def http_app(mcp: Any, settings: Settings, host: str) -> ASGIApp:
    """The Streamable HTTP app (stateless, plain JSON, no SSE: plan Appendix C) behind the
    rate limit, with the Host and Origin checks of transport_security()."""
    # A client that hangs up cancels its call (2026-07-28 requests; the SDK runs legacy ones to
    # the end), so the upstream fetch and its slots are not spent on a reply nobody reads.
    security = transport_security(settings, host)
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        json_cancel_on_disconnect=True,
        transport_security=security,
        host=host,
    )
    return RateLimitMiddleware(
        app,
        RateLimiter(settings.rate_limit_per_min),
        settings.trusted_proxies,
        RateLimiter(settings.global_rate_limit_per_min),
        RateLimiter(settings.search_rate_limit_per_min),
        security,
        getattr(mcp, USAGE_ATTR, None),
    )
