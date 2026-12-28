"""search_posts and similar_posts ranking: the recent pool, since/until, sort."""

from __future__ import annotations

import asyncio
import copy
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp import Client

from haf_ai import server
from haf_ai.controls import CircuitBreaker, InFlightBudget, SearchRunner
from haf_ai.errors import ErrorCode, HafAiError
from haf_ai.upstream import Upstreams

from .conftest import ROOT, as_client
from .test_tools import payload
from .test_tools_week2 import error_code

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
SEARCH = "GET /hivesense-api/posts/search"


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_now", lambda: NOW)


def dated(template: dict[str, Any], name: str, days_old: float, **extra: Any) -> dict[str, Any]:
    post = copy.deepcopy(template)
    post["author"], post["permlink"] = name, f"{name}-post"
    post["created"] = (NOW - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%S")
    post.update(extra)
    return post


def authors(out: dict[str, Any]) -> list[str]:
    return [p["author"] for p in out["posts"]]


async def test_few_recent_matches_add_a_recent_window_search(make_server, node) -> None:
    template = node.search[0]
    node.search = [dated(template, f"old{i}", 2000 + i) for i in range(6)]
    node.ranged_search = [dated(template, "fresh", 3), dated(template, "old0", 2000)]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("search_posts", {"query": "gardening", "limit": 10}))
        again = payload(await client.call_tool("search_posts", {"query": "gardening", "limit": 10}))
    assert node.calls.count(SEARCH) == 2 and again["cached"]
    (ranged,) = (p for p in node.raw_search_params if "from-block" in p)
    assert ranged["from-block"] == "2026-09-23 12:00:00" and ranged["to-block"] == "2026-12-22 12:00:00"
    # The recent window's closest post joins below the best all-time match; old0 is listed once.
    order = authors(out)
    assert order[0] == "old0" and order.index("fresh") < order.index("old5") and order.count("old0") == 1
    assert out["recent_posts_searched_days"] == server.RECENT_WINDOW_DAYS and out["sort"] == "relevance"


async def test_enough_recent_matches_leave_the_window_out(make_server, node) -> None:
    template = node.search[0]
    # Five posts from the last year (older than the 90-day window) are enough; four are not.
    node.search = [dated(template, f"new{i}", 200 + i) for i in range(5)]
    node.ranged_search = [dated(template, "never", 1)]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("search_posts", {"query": "gardening"}))
        node.search = node.search[:4] + [dated(template, "old", 2000)]
        four = payload(await client.call_tool("search_posts", {"query": "other"}))
    assert node.calls.count(SEARCH) == 4
    assert "never" not in authors(out) and "recent_posts_searched_days" not in out
    assert "never" in authors(four)


async def test_the_two_searches_run_together(make_server, node) -> None:
    template = node.search[0]
    node.search = [dated(template, "old", 2000)]
    node.ranged_search = [dated(template, "fresh", 3)]
    node.search_delay_s = 0.5
    async with Client(make_server()) as client:
        started = time.monotonic()
        out = payload(await client.call_tool("search_posts", {"query": "gardening"}))
        elapsed = time.monotonic() - started
    assert set(authors(out)) == {"old", "fresh"} and elapsed < 0.9


@pytest.mark.parametrize("fails", [True, False])
async def test_the_slot_is_held_until_both_searches_end(make_server, node, monkeypatch, fails) -> None:
    """HiveSense still works on the window when the first search failed, or found enough."""
    events: list[str] = []

    async def hivesense_get(self, path, params, *, timeout_s=None):
        if "from-block" in params:
            await asyncio.sleep(0.1)
            events.append("window done")
            return []
        if fails:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "down")
        return [dated(node.search[0], f"new{i}", 1) for i in range(server.RECENT_MIN)]

    monkeypatch.setattr(Upstreams, "hivesense_get", hivesense_get)
    monkeypatch.setattr(InFlightBudget, "release", lambda self: events.append("slot free"))
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "gardening"})
    assert result.is_error is fails and events == ["window done", "slot free"]


def test_the_recent_pool_counts_less_than_the_all_time_one() -> None:
    assert 0 < server.RECENT_FACTOR < 1


@pytest.mark.parametrize(
    ("error", "asked_again"),
    [((400, {"code": "P0001", "message": "unknown parameter"}), False),
     ((500, {"code": "XX000", "message": "embedding server error"}), True)],
)
async def test_a_failed_recent_search_keeps_the_all_time_answer(make_server, node, error, asked_again) -> None:
    template = node.search[0]
    node.search = [dated(template, f"old{i}", 2000) for i in range(3)]
    node.ranged_search_error = error
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "gardening"})
        await client.call_tool("search_posts", {"query": "another"})
        status = payload(await client.call_tool("node_status", {}))
    out = payload(result)
    assert not result.is_error and sorted(authors(out)) == ["old0", "old1", "old2"]
    assert "recent_posts_searched_days" not in out
    assert status["search_breaker"] == "closed"
    # A refused date filter is not asked for again; a failure is.
    ranged = [p for p in node.raw_search_params if "from-block" in p]
    assert len(ranged) == (2 if asked_again else 1)


async def test_a_slow_recent_search_times_out_and_is_not_charged(make_server, node, monkeypatch) -> None:
    monkeypatch.setattr(server, "RECENT_TIMEOUT_S", 0.3)
    charged: list[float] = []
    monkeypatch.setattr(CircuitBreaker, "record", lambda self, client, **kw: charged.append(kw["elapsed_s"]))
    template = node.search[0]
    node.search = [dated(template, "old", 2000)]
    node.ranged_search = [dated(template, "late", 1)]
    node.ranged_search_delay_s = 0.5
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("search_posts", {"query": "gardening"}))
    assert authors(out) == ["old"] and "recent_posts_searched_days" not in out
    assert len(charged) == 1 and charged[0] < 0.3


async def test_the_breaker_is_charged_only_the_time_given() -> None:
    async def fetch() -> dict[str, float]:
        await asyncio.sleep(0.05)
        return {"charged_s": 0.0}

    for charged, paused in ((lambda r: r["charged_s"], False), (None, True)):
        breaker = CircuitBreaker(slow_s=0.01, client_trip_after=1)
        runner = SearchRunner(breaker, InFlightBudget(slots=1, queue_s=1), wait_s=2)
        await as_client("c", runner.run("k", fetch, lambda r: None, charged))
        try:
            breaker.admit("c")
            assert not paused
        except Exception:
            assert paused


async def test_since_until_map_to_one_ranged_search(make_server, node) -> None:
    template = node.search[0]
    late = dated(template, "late", 0, created="2026-12-01T05:00:00")  # in the widened day only
    node.ranged_search = [dated(template, "inrange", 40), late]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool(
            "search_posts", {"query": "gardening", "since": "2026-10-01", "until": "2026-12-01T06:30:00+02:00"}
        ))
        open_end = payload(await client.call_tool("search_posts", {"query": "gardening", "since": "2026-10-01"}))
    assert authors(out) == ["inrange"]
    assert out["since"] == "2026-10-01T00:00:00Z" and out["until"] == "2026-12-01T04:30:00Z"
    # HiveSense is asked for whole days; posts outside the caller's range are dropped.
    assert node.raw_search_params[0]["from-block"] == "2026-10-01 00:00:00"
    assert node.raw_search_params[0]["to-block"] == "2026-12-02 00:00:00"
    assert authors(open_end) == ["inrange", "late"]
    # A different window is a different cache entry; no recent pool on a ranged search.
    assert not open_end["cached"] and open_end["until"] is None
    assert "to-block" not in node.raw_search_params[1]
    assert node.calls.count(SEARCH) == 2


async def test_bad_sort_and_dates_are_invalid_arguments(make_server, node) -> None:
    async with Client(make_server()) as client:
        results = [
            await client.call_tool("search_posts", {"query": "a", "sort": "votes"}),
            await client.call_tool("search_posts", {"query": "a", "since": "last week"}),
            await client.call_tool("search_posts", {"query": "a", "since": "2026-12-01", "until": "2026-11-01"}),
            await client.call_tool("search_posts", {"query": "a", "since": "2026-12-02", "until": "2026-12-01"}),
            await client.call_tool("search_posts", {"query": "a", "since": "0001-01-01T00:00:00+05:00"}),
            await client.call_tool("similar_posts", {"author": ROOT[0], "permlink": ROOT[1], "sort": "votes"}),
        ]
    assert {error_code(r) for r in results} == {"invalid_argument"}
    assert node.calls.count(SEARCH) == 0


async def test_a_range_hivesense_refuses_is_an_invalid_argument(make_server, node) -> None:
    node.ranged_search_error = (400, {"code": "P0001", "message": "Block range too wide"})
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "a", "since": "2026-11-01"})
    assert error_code(result) == "invalid_argument" and node.calls.count(SEARCH) == 1


@pytest.mark.parametrize(
    "args",
    [{"since": "2026-09-01"}, {"since": "2026-01-01", "until": "2026-06-01"}, {"since": "2026-12-23"}],
)
async def test_too_wide_or_future_ranges_are_refused_before_hivesense(make_server, node, args) -> None:
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "a", **args})
    assert error_code(result) == "invalid_argument" and node.calls.count(SEARCH) == 0


async def test_until_alone_starts_the_widest_range_before_it(make_server, node) -> None:
    node.ranged_search = []
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("search_posts", {"query": "a", "until": "2026-11-30"}))
    assert out["since"] == "2026-08-31T00:00:00Z" and out["until"] == "2026-12-01T00:00:00Z"
    assert node.raw_search_params[0]["from-block"] == "2026-08-31 00:00:00"


async def test_ranges_share_a_cache_entry_per_day(make_server, node) -> None:
    node.ranged_search = []
    async with Client(make_server()) as client:
        first = payload(await client.call_tool("search_posts", {"query": "a", "since": "2026-11-01T03:00:00"}))
        second = payload(await client.call_tool("search_posts", {"query": "a", "since": "2026-11-01T17:45:10"}))
    assert not first["cached"] and second["cached"] and node.calls.count(SEARCH) == 1
    assert second["since"] == "2026-11-01T17:45:10Z"


async def test_an_end_past_now_is_left_open(make_server, node) -> None:
    node.ranged_search = []
    async with Client(make_server()) as client:
        await client.call_tool("search_posts", {"query": "a", "since": "2026-12-01", "until": "2026-12-22T13:00:00"})
    assert "to-block" not in node.raw_search_params[0]


async def test_ranged_searches_of_different_clients_run_side_by_side(make_server, node) -> None:
    srv = make_server()
    node.ranged_search = []
    node.ranged_search_delay_s = 0.3

    async def ranged(client: str, query: str) -> Any:
        return await as_client(client, srv.call_tool("search_posts", {"query": query, "since": "2026-12-01"}))

    first = asyncio.create_task(ranged("a", "one"))
    await asyncio.sleep(0.1)
    second = await ranged("b", "two")
    assert not (await first).is_error and not second.is_error
    assert payload(await srv.call_tool("node_status", {}))["search_breaker"] == "closed"


async def test_a_short_range_is_widened_to_whole_hours_only(make_server, node) -> None:
    template = node.search[0]
    node.ranged_search = [
        dated(template, "inside", 0, created="2026-12-20T10:30:00"),
        dated(template, "before", 0, created="2026-12-20T09:15:00"),
    ]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool(
            "search_posts", {"query": "a", "since": "2026-12-20T09:30:00", "until": "2026-12-20T11:10:00"}
        ))
    assert authors(out) == ["inside"]
    assert node.raw_search_params[0]["from-block"] == "2026-12-20 09:00:00"
    assert node.raw_search_params[0]["to-block"] == "2026-12-20 12:00:00"


async def test_a_range_of_a_week_is_widened_to_whole_days(make_server, node) -> None:
    node.ranged_search = []
    async with Client(make_server()) as client:
        await client.call_tool(
            "search_posts", {"query": "a", "since": "2026-12-01T09:30:00", "until": "2026-12-08T09:30:00"}
        )
    assert node.raw_search_params[0]["from-block"] == "2026-12-01 00:00:00"
    assert node.raw_search_params[0]["to-block"] == "2026-12-09 00:00:00"


@pytest.mark.parametrize(
    "args",
    [
        {"since": "2026-12-25", "until": "2026-12-30"},  # both after now
        {"until": "0001-01-02"},  # the default start is before year 1
        {"since": "2026-12-01", "until": "9999-12-31T23:59:59"},
        {"since": "2026-12-01T00:00:00Z", "until": "9999-12-31"},
    ],
)
async def test_future_and_out_of_range_dates_are_invalid_arguments(make_server, node, args) -> None:
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "a", **args})
    assert error_code(result) == "invalid_argument" and node.calls.count(SEARCH) == 0


async def test_a_far_until_counts_the_span_up_to_now(make_server, node) -> None:
    node.ranged_search = []
    async with Client(make_server()) as client:
        short = payload(await client.call_tool(
            "search_posts", {"query": "a", "since": "2026-12-20", "until": "2027-06-01"}
        ))
        alone = payload(await client.call_tool("search_posts", {"query": "b", "until": "2027-06-01"}))
    assert short["since"] == "2026-12-20T00:00:00Z" and "to-block" not in node.raw_search_params[0]
    # until alone starts 92 days before now, not before until.
    assert alone["since"] == "2026-09-21T12:00:00Z"


async def test_sort_recent_lists_newest_first_from_the_same_cache_entry(make_server, node) -> None:
    template = node.search[0]
    node.search = [dated(template, "mid", 400), dated(template, "newest", 2), dated(template, "oldest", 3000)]
    node.ranged_search = []
    async with Client(make_server()) as client:
        rel = payload(await client.call_tool("search_posts", {"query": "x"}))
        new = payload(await client.call_tool("search_posts", {"query": "x", "sort": "recent"}))
    assert authors(new) == ["newest", "mid", "oldest"] and new["sort"] == "recent" and new["cached"]
    assert rel["sort"] == "relevance"


async def test_reception_reorders_close_matches_but_caps(make_server, node) -> None:
    template = node.search[0]
    plain = {"stats": {"total_votes": 0}, "payout": "0.000", "author_reputation": 25}
    huge = {"stats": {"total_votes": 10**7}, "payout": "9999999.000", "author_reputation": 99}
    node.search = [
        dated(template, "plain", 2000, **plain),
        dated(template, "liked", 2000, **{"stats": {"total_votes": 300}, "payout": "60.000",
                                          "author_reputation": 72}),
    ] + [dated(template, f"filler{i}", 2000, **plain) for i in range(20)] + [
        dated(template, "whale", 2000, **huge),
    ]
    node.ranged_search = []
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("search_posts", {"query": "x", "limit": 20}))
    order = authors(out)
    assert order[0] == "liked"
    # Votes, payout and reputation past their caps cannot lift a far match above close ones.
    assert "whale" not in order[:10]


async def test_similar_posts_sorts(make_server, node) -> None:
    template = node.similar[1]
    node.similar = [dated(template, "older", 3000), dated(template, "newer", 5)]
    async with Client(make_server()) as client:
        rel = payload(await client.call_tool("similar_posts", {"author": ROOT[0], "permlink": ROOT[1]}))
        new = payload(await client.call_tool(
            "similar_posts", {"author": ROOT[0], "permlink": ROOT[1], "sort": "recent"}
        ))
    assert rel["sort"] == "relevance" and new["sort"] == "recent" and new["cached"]
    assert authors(new) == ["newer", "older"]
    # Equal reception, adjacent ranks: the far newer one passes the older closest match.
    assert authors(rel) == ["newer", "older"]


async def test_a_bare_until_date_includes_that_day(make_server, node) -> None:
    node.ranged_search = []
    async with Client(make_server()) as client:
        out = payload(await client.call_tool(
            "search_posts", {"query": "a", "since": "2026-12-01", "until": "2026-12-01"}
        ))
    assert out["since"] == "2026-12-01T00:00:00Z" and out["until"] == "2026-12-02T00:00:00Z"
    assert node.raw_search_params[0]["to-block"] == "2026-12-02 00:00:00"


@pytest.mark.parametrize("until", ["20261201", "2026-W49-2", "2026-12-01Z"])
def test_every_bare_date_form_includes_that_day(until: str) -> None:
    assert server._when(until, "until", day_end=True) == datetime(2026, 12, 2, tzinfo=UTC)
    assert server._when("2026-12-01T00:00:00", "until", day_end=True) == datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_a_date_without_a_zone_is_utc_whatever_the_local_zone(monkeypatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        assert server._when("2026-10-01T00:00:00", "since") == datetime(2026, 10, 1, tzinfo=UTC)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


async def test_sort_recent_includes_the_recent_pool(make_server, node) -> None:
    template = node.search[0]
    node.search = [dated(template, "old", 2000)]
    node.ranged_search = [dated(template, "fresh", 3)]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("search_posts", {"query": "x", "sort": "recent"}))
    assert authors(out) == ["fresh", "old"]


async def test_a_refused_date_filter_is_asked_again_after_a_while(make_server, node, monkeypatch) -> None:
    monkeypatch.setattr(server, "RECENT_REFUSED_S", 0.0)
    template = node.search[0]
    node.search = [dated(template, "old", 2000)]
    node.ranged_search_error = (400, {"code": "P0001", "message": "unknown parameter"})
    async with Client(make_server()) as client:
        await client.call_tool("search_posts", {"query": "one"})
        await client.call_tool("search_posts", {"query": "two"})
    assert len([p for p in node.raw_search_params if "from-block" in p]) == 2


async def test_no_recent_search_without_time_left_in_the_callers_wait(make_server, node) -> None:
    template = node.search[0]
    node.search = [dated(template, "old", 2000)]
    node.ranged_search = [dated(template, "fresh", 3)]
    async with Client(make_server(search_timeout_s=server.RECENT_TIMEOUT_S + 0.5)) as client:
        out = payload(await client.call_tool("search_posts", {"query": "x"}))
    assert authors(out) == ["old"] and node.calls.count(SEARCH) == 1


async def test_the_sorts_are_an_enum_in_the_tool_schema(make_server) -> None:
    async with Client(make_server()) as client:
        tools = {t.name: t.input_schema for t in (await client.list_tools()).tools}
    assert tools["search_posts"]["properties"]["sort"]["enum"] == list(server.SEARCH_SORTS)
    assert tools["similar_posts"]["properties"]["sort"]["enum"] == list(server.SEARCH_SORTS)
    assert tools["get_ranked_posts"]["properties"]["sort"]["enum"] == list(server.RANKED_SORTS)
    assert tools["get_account_posts"]["properties"]["sort"]["enum"] == ["posts", "comments", "replies"]
