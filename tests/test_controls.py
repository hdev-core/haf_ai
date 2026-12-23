"""The load controls on a fake clock."""

from __future__ import annotations

from haf_ai.controls import TTLCache
from haf_ai.ids import is_post_id


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_cache_expires_and_evicts_the_oldest() -> None:
    clock = Clock()
    cache = TTLCache(ttl_s=10, max_entries=2, clock=clock)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1  # a is now the most recently used
    cache.put("c", 3)
    assert cache.get("b") is None and cache.get("a") == 1 and cache.get("c") == 3
    clock.now += 10
    assert cache.get("a") is None and len(cache) == 1


def test_ids_reject_a_trailing_newline() -> None:
    assert not is_post_id("alice\n", "post")
    assert not is_post_id("alice", "post\n")
    assert is_post_id("alice", "post")


def test_the_user_agent_carries_the_package_version() -> None:
    from haf_ai import __version__
    from haf_ai.upstream import Upstreams

    from .conftest import settings

    assert Upstreams(settings())._client.headers["User-Agent"] == f"haf-ai/{__version__}"
