"""Settings, read from HAF_AI_* environment variables (the node's .env naming)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse


def _env(name: str, default: str) -> str:
    """HAF_AI_<name>; unset and empty alike give the default, as in the other HAF apps
    (haf_fyp's env_or_default). An upstream is switched off with the value `off`."""
    value = os.environ.get(f"HAF_AI_{name}", "").strip()
    return value or default


def _url(name: str, default: str) -> str:
    value = _env(name, default)
    return "" if value.lower() == "off" else value.rstrip("/")


def _list(name: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in _env(name, "").split(",") if v.strip())


def _resolver_url(value: str) -> str:
    """An absolute http(s) URL without query or fragment, or "" (off). Links are built from it,
    so anything else stops the server at start rather than hand out broken links."""
    url = value.rstrip("/")
    if url.lower() == "off":
        return ""
    if url:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError(f"HAF_AI_RESOLVER_URL must be an http(s) URL without query: {value!r}")
    return url


@dataclass(frozen=True)
class Settings:
    # Base URL of the HAF API node; the upstream URLs below default to paths under it.
    node_url: str
    # hivemind is reached as JSON-RPC at the node root (the gateway routes bridge.* to it).
    hivemind_url: str
    # HiveSense REST root; "" (HAF_AI_HIVESENSE_URL=off) disables HiveSense (degraded mode).
    hivesense_url: str
    # The front end every post link opens on (directly, or through the citation resolver).
    frontend_url: str
    # haf_stats REST root, read by node_status and network_stats; "" (HAF_AI_HAF_STATS_URL=off): neither.
    haf_stats_url: str
    # Account whose mute lists filter results; empty means no observer.
    observer: str
    timeout_s: float
    # Embedding-backed search (plan Appendix B): per-call timeout, in-flight slots, queue wait.
    search_timeout_s: float
    search_slots: int
    search_queue_s: float
    # Result cache for search and similar_posts.
    cache_ttl_s: float
    cache_max_entries: int
    # Per-client tool calls per minute in HTTP mode; 0 disables the limit.
    rate_limit_per_min: int
    # Peers whose X-Real-IP header names the client (the node's Caddy, through Varnish and
    # HAProxy); comma-separated addresses or CIDR ranges.
    trusted_proxies: tuple[str, ...]
    # Host and Origin values HTTP mode accepts (comma-separated; a `host:*` entry matches any
    # port). See web.transport_security: an empty or `*` host list skips the Host check; Origin
    # is checked whenever a request has one, unless the list contains `*`.
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    log_level: str = "INFO"
    # The node's public address, shown by node_status; empty leaves it out (node_url is often
    # an internal address such as http://haproxy:7002).
    public_url: str = ""
    # Tool calls per minute from all clients together (HTTP mode; 0: no global limit). A client
    # with many addresses (an IPv6 /48 holds 65,536 /64 buckets) still meets this one.
    global_rate_limit_per_min: int = 0
    # search_posts and similar_posts calls together per minute per client (HTTP mode; 0: none
    # beyond rate_limit_per_min): each uncached search costs an embedding on the model HiveSense
    # shares with live search, and both a vector search on its database (web.SEARCH_TOOLS).
    search_rate_limit_per_min: int = 0
    # Distinct clients whose searches must fail or be slow before search pauses for everyone;
    # fewer only pause the clients concerned (controls.CircuitBreaker). At least 2.
    breaker_clients: int = 3
    # The public address HAF AI is reached at (for the node's stack: https://<site>/haf-ai-api).
    # Set, it turns the citation resolver on: post links become <it>/go/@author/permlink, which
    # counts the click and redirects to frontend_url (citations.py). Empty: direct links.
    resolver_url: str = ""
    # Where the resolver's click counts are kept (a volume in the node's stack); empty: memory
    # only, gone on restart.
    data_dir: str = ""
    # Usage metrics (usage.py), off unless "on": calls per day, tool, outcome and client, and
    # pseudonymous weekly callers and readers, kept in data_dir.
    metrics: bool = False
    # User-Agent substrings (any case) of requests the metrics leave out: our own probes.
    metrics_ignore_ua: tuple[str, ...] = ("haf-ai-probe",)
    # haf_block_explorer's REST root (witnesses, proposals, HBD) and the node's hived JSON-RPC, read
    # for the HP value of VESTS. "" (`off`) for either: the reports that need it are unavailable.
    hafbe_url: str = ""
    hived_url: str = ""
    # HAfAH's REST root, read for the operations of expired votes; "" (`off`): expired_votes is unavailable.
    hafah_url: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        node = _env("NODE_URL", "https://api.hive.blog").rstrip("/")
        return cls(
            node_url=node,
            hivemind_url=_env("HIVEMIND_URL", node).rstrip("/"),
            hivesense_url=_url("HIVESENSE_URL", f"{node}/hivesense-api"),
            frontend_url=_env("FRONTEND_URL", "https://hive.blog").rstrip("/"),
            haf_stats_url=_url("HAF_STATS_URL", f"{node}/haf-stats-api"),
            observer=_env("OBSERVER", ""),
            timeout_s=float(_env("TIMEOUT_S", "15")),
            search_timeout_s=float(_env("SEARCH_TIMEOUT_S", "15")),
            search_slots=int(_env("SEARCH_SLOTS", "2")),
            search_queue_s=float(_env("SEARCH_QUEUE_S", "2")),
            cache_ttl_s=float(_env("CACHE_TTL_S", "600")),
            # At least 1: a cache of 0 or fewer entries cannot store and fails every search.
            cache_max_entries=max(1, int(_env("CACHE_MAX_ENTRIES", "200"))),
            rate_limit_per_min=int(_env("RATE_LIMIT_PER_MIN", "60")),
            trusted_proxies=_list("TRUSTED_PROXIES"),
            allowed_hosts=_list("ALLOWED_HOSTS"),
            allowed_origins=_list("ALLOWED_ORIGINS"),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            public_url=_env("PUBLIC_URL", "").rstrip("/"),
            global_rate_limit_per_min=int(_env("GLOBAL_RATE_LIMIT_PER_MIN", "600")),
            search_rate_limit_per_min=int(_env("SEARCH_RATE_LIMIT_PER_MIN", "10")),
            breaker_clients=max(2, int(_env("BREAKER_CLIENTS", "3"))),
            resolver_url=_resolver_url(_env("RESOLVER_URL", "")),
            data_dir=_env("DATA_DIR", ""),
            metrics=_env("METRICS", "off").lower() == "on",
            metrics_ignore_ua=tuple(
                v.strip() for v in _env("METRICS_IGNORE_UA", "haf-ai-probe").split(",") if v.strip()
            ),
            hafbe_url=_url("HAFBE_URL", f"{node}/hafbe-api"),
            hived_url=_url("HIVED_URL", node),
            hafah_url=_url("HAFAH_URL", f"{node}/hafah-api"),
        )
