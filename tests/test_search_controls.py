"""Search load controls across clients: per-client pause, the distinct-client quorum, HAF AI's own
recovery probe, one search in flight per client, and the per-client search rate limit."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from typing import Any

import pytest
from starlette.testclient import TestClient

from haf_ai import server, web
from haf_ai.controls import PROBE_RETRY_S, CircuitBreaker, InFlightBudget, SearchRunner
from haf_ai.errors import ErrorCode, HafAiError

from .conftest import ROOT, FakeNode, as_client
from .test_tools import payload
from .test_tools_week2 import error_code
from .test_web import HEADERS, make_client


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def message(result: Any) -> str:
    return result.structured_content["error"]["message"]


async def until(condition: Callable[[], bool]) -> None:
    """Wait (5 s at most) for background work, a probe or a search outliving its caller, without
    a fixed sleep: the state it changes has no event to wait on."""
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


def busy_after(fn: Callable[[], Any]) -> HafAiError:
    with pytest.raises(HafAiError) as exc:
        fn()
    assert exc.value.code is ErrorCode.BUSY
    return exc.value


def opened(clock: Clock, **kw: Any) -> CircuitBreaker:
    """A breaker opened by two clients."""
    breaker = CircuitBreaker(trip_clients=2, clock=clock, **kw)
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.record("b", ok=False, elapsed_s=1)
    assert breaker.state == "open"
    return breaker


# --- the breaker on a fake clock ---------------------------------------------------------------


def test_one_client_cannot_open_the_breaker_however_often_it_fails() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_clients=3, client_trip_after=2, client_pause_s=60, clock=clock)
    for _ in range(20):
        breaker.record("evil", ok=False, elapsed_s=1)
        breaker.record("evil", ok=True, elapsed_s=30)  # slow counts as bad
    assert breaker.state == "closed"
    paused = busy_after(lambda: breaker.admit("evil"))
    assert "this client" in paused.message and paused.retry_after_s == 60
    breaker.admit("good")  # everyone else still searches
    clock.now += 60
    breaker.admit("evil")  # the pause ends


def test_the_breaker_needs_at_least_two_clients() -> None:
    with pytest.raises(ValueError):
        CircuitBreaker(trip_clients=1)


def test_distinct_clients_open_the_breaker_for_everyone() -> None:
    breaker = CircuitBreaker(trip_clients=3, clock=Clock())
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.record("b", ok=False, elapsed_s=1)
    breaker.record("b", ok=False, elapsed_s=1)  # the same client twice still counts once
    assert breaker.state == "closed"
    breaker.record("c", ok=True, elapsed_s=11)
    assert breaker.state == "open"
    paused = busy_after(lambda: breaker.admit("someone-new"))
    assert "search is paused" in paused.message and paused.retry_after_s == 60


def test_a_good_search_resets_the_quorum() -> None:
    breaker = CircuitBreaker(trip_clients=3, clock=Clock())
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.record("b", ok=False, elapsed_s=1)
    breaker.record("x", ok=True, elapsed_s=1)
    breaker.record("c", ok=False, elapsed_s=1)
    assert breaker.state == "closed"


def test_old_failures_leave_the_quorum_window() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_clients=3, window_s=120, clock=clock)
    breaker.record("a", ok=False, elapsed_s=1)
    clock.now += 121
    breaker.record("b", ok=False, elapsed_s=1)
    breaker.record("c", ok=False, elapsed_s=1)
    assert breaker.state == "closed"
    breaker.record("d", ok=False, elapsed_s=1)
    assert breaker.state == "open"


def test_a_client_failing_again_moves_to_the_end_of_the_window() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_clients=3, window_s=120, client_trip_after=99, clock=clock)
    breaker.record("a", ok=False, elapsed_s=1)
    clock.now += 1
    breaker.record("b", ok=False, elapsed_s=1)
    clock.now += 199
    breaker.record("a", ok=False, elapsed_s=1)  # b's failure is now 199 s old
    clock.now += 1
    breaker.record("c", ok=False, elapsed_s=1)
    assert breaker.state == "closed"


def test_a_clients_strikes_reset_on_success_on_a_pause_and_with_time() -> None:
    clock = Clock()
    breaker = CircuitBreaker(client_trip_after=2, window_s=120, client_pause_s=60, clock=clock)
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.record("a", ok=True, elapsed_s=1)
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.admit("a")  # not two in a row
    clock.now += 121
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.admit("a")  # the earlier strike expired
    breaker.record("a", ok=False, elapsed_s=1)
    busy_after(lambda: breaker.admit("a"))
    clock.now += 60
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.admit("a")  # the pause cleared its strikes: one bad search does not pause it again


def test_only_the_probe_closes_the_breaker_and_a_bad_probe_backs_off() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60, max_reset_s=200)
    breaker.record("a", ok=True, elapsed_s=1)  # a user's search finishing well: still open
    assert breaker.state == "open" and not breaker.probe_due()
    clock.now += 60
    assert breaker.probe_due()
    assert busy_after(lambda: breaker.admit("x")).retry_after_s == 5  # a probe is due
    breaker.start_probe()
    assert not breaker.probe_due()  # one probe at a time
    breaker.end_probe("bad")
    clock.now += 119
    assert breaker.state == "open"  # the wait doubled to 120 s
    clock.now += 1
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=30)  # slow: as bad as a failure
    clock.now += 199
    assert breaker.state == "open"  # 240 s capped at 200
    clock.now += 1
    assert breaker.probe_due()
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=1)
    assert breaker.state == "closed"


def test_a_late_failure_while_open_changes_nothing() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60)
    clock.now += 60
    breaker.start_probe()
    breaker.end_probe("bad")  # wait 120 s
    for client in "cde":  # searches started before it opened, failing now
        breaker.record(client, ok=False, elapsed_s=1)
    clock.now += 119
    assert breaker.state == "open"


@pytest.mark.parametrize(("verdict", "next_probe_s"), [("soon", PROBE_RETRY_S), ("later", 60)])
def test_a_probe_without_a_verdict_waits_before_the_next(verdict: str, next_probe_s: float) -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60)
    clock.now += 60
    breaker.start_probe()
    breaker.end_probe(verdict)
    assert not breaker.probe_due()
    clock.now += next_probe_s - 0.5
    assert not breaker.probe_due()
    clock.now += 0.5
    assert breaker.probe_due()


def test_reopening_soon_after_a_close_doubles_the_wait() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60, max_reset_s=600)
    for wait in (60, 120, 240):
        clock.now += wait
        breaker.start_probe()
        breaker.end_probe("ok", elapsed_s=1)
        assert breaker.state == "closed"
        breaker.record("a", ok=False, elapsed_s=1)
        breaker.record("b", ok=False, elapsed_s=1)  # reopened at once
        clock.now += 2 * wait - 1
        assert breaker.state == "open"
        clock.now += 1 - 2 * wait
    clock.now += 480
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=1)
    clock.now += 600  # a long quiet spell: back to reset_s
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.record("b", ok=False, elapsed_s=1)
    clock.now += 60
    assert breaker.state == "half_open"


# --- the runner ----------------------------------------------------------------------------------


def fetcher(calls: list[str], name: str, delay: float = 0.0, gate: asyncio.Event | None = None):
    async def fetch() -> str:
        calls.append(name)
        if gate is not None:
            await gate.wait()
        await asyncio.sleep(delay)
        return name

    return fetch


async def test_one_search_in_flight_per_client() -> None:
    calls: list[str] = []
    gate = asyncio.Event()
    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=3, queue_s=0.1), wait_s=5)
    first = asyncio.create_task(as_client("a", runner.run("x", fetcher(calls, "x", gate=gate), lambda r: None)))
    await until(lambda: calls == ["x"])
    busy = await asyncio.gather(as_client("a", runner.run("y", fetcher(calls, "y"), lambda r: None)),
                                return_exceptions=True)
    assert isinstance(busy[0], HafAiError) and "already has a search running" in busy[0].message
    assert await as_client("b", runner.run("z", fetcher(calls, "z"), lambda r: None)) == "z"
    gate.set()
    assert await first == "x"
    assert await as_client("a", runner.run("y", fetcher(calls, "y"), lambda r: None)) == "y"  # free again
    assert calls == ["x", "z", "y"]


async def test_the_client_turn_outlives_its_callers_timeout() -> None:
    calls: list[str] = []
    gate = asyncio.Event()
    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=3, queue_s=0.1), wait_s=0.02)
    with pytest.raises(HafAiError):  # "still running"
        await as_client("a", runner.run("x", fetcher(calls, "x", gate=gate), lambda r: None))
    with pytest.raises(HafAiError) as exc:
        await as_client("a", runner.run("y", fetcher(calls, "y"), lambda r: None))
    assert "already has a search running" in exc.value.message and calls == ["x"]
    gate.set()


async def test_joining_a_running_search_takes_no_slot_and_no_client_turn() -> None:
    calls: list[str] = []
    gate = asyncio.Event()
    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=2, queue_s=0.05), wait_s=5)
    started = asyncio.create_task(as_client("a", runner.run("x", fetcher(calls, "x", gate=gate), lambda r: None)))
    await until(lambda: calls == ["x"])
    # b and a both join x; while b waits on it, b starts a search of its own in the second slot.
    joined = asyncio.create_task(as_client("b", runner.run("x", fetcher(calls, "x"), lambda r: None)))
    again = asyncio.create_task(as_client("a", runner.run("x", fetcher(calls, "x"), lambda r: None)))
    await asyncio.sleep(0)
    assert await as_client("b", runner.run("y", fetcher(calls, "y"), lambda r: None)) == "y"
    gate.set()
    assert await asyncio.gather(started, joined, again) == ["x", "x", "x"]
    assert calls == ["x", "y"]


async def test_a_search_waiting_for_a_slot_is_joined_too() -> None:
    calls: list[str] = []
    gate = asyncio.Event()
    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=1, queue_s=5), wait_s=5)
    blocker = asyncio.create_task(as_client("c", runner.run("o", fetcher(calls, "o", gate=gate), lambda r: None)))
    await until(lambda: calls == ["o"])
    # q waits for the only slot; b (and a again) ask for q meanwhile and join it.
    waiting = [
        asyncio.create_task(as_client(c, runner.run("q", fetcher(calls, "q"), lambda r: None))) for c in "aba"
    ]
    await asyncio.sleep(0.01)
    gate.set()
    assert await asyncio.gather(*waiting) == ["q", "q", "q"] and await blocker == "o"
    assert calls == ["o", "q"]
    assert await as_client("b", runner.run("r", fetcher(calls, "r"), lambda r: None)) == "r"  # b's turn is free


async def test_a_cancelled_caller_waiting_for_a_slot_frees_its_turn() -> None:
    budget = InFlightBudget(slots=1, queue_s=5)
    runner = SearchRunner(CircuitBreaker(), budget, wait_s=5)
    await budget.acquire()
    caller = asyncio.create_task(as_client("a", runner.run("q", fetcher([], "q"), lambda r: None)))
    await asyncio.sleep(0.01)
    caller.cancel()  # the search itself keeps waiting for its slot
    with pytest.raises(asyncio.CancelledError):
        await caller
    budget.release()
    await until(lambda: not runner._running)
    assert await as_client("a", runner.run("r", fetcher([], "r"), lambda r: None)) == "r"


async def test_a_search_cancelled_before_it_starts_frees_the_turn_and_key() -> None:
    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=1, queue_s=1), wait_s=5)
    caller = asyncio.create_task(runner.run("q", fetcher([], "q"), lambda r: None))  # client "local"
    await asyncio.sleep(0)  # the caller registered the search; the search has not taken a step
    runner._running["q"].cancel()  # so no finally of its own runs
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not runner._running and not runner._clients
    assert await runner.run("q", fetcher([], "q"), lambda r: None) == "q"


async def test_a_refused_search_frees_the_clients_turn() -> None:
    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=1, queue_s=0.05), wait_s=1)

    async def refused() -> None:
        raise HafAiError(ErrorCode.INVALID_ARGUMENT, "bad query")

    with pytest.raises(HafAiError):
        await as_client("a", runner.run("q", refused, lambda r: None))
    assert await as_client("a", runner.run("r", fetcher([], "r"), lambda r: None)) == "r"


async def test_a_full_budget_frees_the_clients_turn() -> None:
    budget = InFlightBudget(slots=1, queue_s=0.01)
    runner = SearchRunner(CircuitBreaker(), budget, wait_s=1)
    await budget.acquire()
    with pytest.raises(HafAiError) as exc:
        await as_client("a", runner.run("q", fetcher([], "q"), lambda r: None))
    assert "budget is full" in exc.value.message
    budget.release()
    assert await as_client("a", runner.run("q", fetcher([], "q"), lambda r: None)) == "q"


def probing_runner(clock: Clock, probe: Callable[[], Any], slots: int = 2) -> tuple[CircuitBreaker, SearchRunner]:
    breaker = opened(clock, reset_s=60)
    clock.now += 60
    return breaker, SearchRunner(breaker, InFlightBudget(slots=slots, queue_s=0.01), wait_s=1, probe=probe)


async def test_the_open_breaker_is_tested_by_one_probe_not_by_users() -> None:
    clock = Clock()
    probes = 0
    release = asyncio.Event()

    async def probe() -> None:
        nonlocal probes
        probes += 1
        await release.wait()

    breaker, runner = probing_runner(clock, probe)
    calls: list[str] = []
    for i in range(5):  # probe due: the first call starts it; users are still refused
        with pytest.raises(HafAiError):
            await as_client(f"v{i}", runner.run(f"p{i}", fetcher(calls, f"p{i}"), lambda r: None))
    await until(lambda: probes == 1)
    assert calls == [] and breaker.state == "half_open"
    release.set()
    await until(lambda: breaker.state == "closed")
    assert probes == 1
    assert await as_client("w", runner.run("q", fetcher(calls, "q"), lambda r: None)) == "q"


@pytest.mark.parametrize(
    ("error", "next_probe_s"),
    [
        (ErrorCode.SOURCE_UNAVAILABLE, 120),  # bad: the wait doubles
        (ErrorCode.INVALID_ARGUMENT, 120),  # HAF AI's own query refused: bad too
        (ErrorCode.NOT_FOUND, 120),
        (ErrorCode.BUSY, 60),  # a 429: wait again, not doubled
    ],
)
async def test_a_probe_answer_is_never_retried_at_once(error: ErrorCode, next_probe_s: float) -> None:
    clock = Clock()
    probes = 0

    async def probe() -> None:
        nonlocal probes
        probes += 1
        raise HafAiError(error, "no")

    breaker, runner = probing_runner(clock, probe)
    calls: list[str] = []
    for i in range(20):
        with pytest.raises(HafAiError):
            await as_client(f"u{i}", runner.run(f"q{i}", fetcher(calls, f"q{i}"), lambda r: None))
        await asyncio.sleep(0)
    await until(lambda: not breaker._probing)
    assert probes == 1 and calls == [] and breaker.state == "open"
    clock.now += next_probe_s - 1
    assert not breaker.probe_due()
    clock.now += 1
    assert breaker.probe_due()


async def test_a_probe_without_a_free_slot_waits_a_few_seconds() -> None:
    clock = Clock()
    probes = 0

    async def probe() -> None:
        nonlocal probes
        probes += 1

    breaker, runner = probing_runner(clock, probe, slots=1)
    await runner.budget.acquire()  # a search from before the breaker opened still holds the slot
    for i in range(5):
        with pytest.raises(HafAiError):
            await as_client(f"u{i}", runner.run(f"q{i}", fetcher([], "q"), lambda r: None))
        await until(lambda: not breaker._probing)
    assert probes == 0 and not breaker.probe_due()
    clock.now += PROBE_RETRY_S
    assert breaker.probe_due()


async def test_a_cancelled_probe_does_not_stick() -> None:
    clock = Clock()

    async def probe() -> None:
        await asyncio.sleep(10)

    breaker, runner = probing_runner(clock, probe)
    with pytest.raises(HafAiError):
        await as_client("u", runner.run("q", fetcher([], "q"), lambda r: None))
    assert runner._probe_task is not None
    await asyncio.sleep(0)
    runner._probe_task.cancel()
    await until(lambda: not breaker._probing)
    clock.now += PROBE_RETRY_S
    assert breaker.probe_due()


async def test_a_probe_cancelled_while_waiting_for_a_slot_does_not_stick() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60)
    clock.now += 60

    async def probe() -> None:
        pass

    runner = SearchRunner(breaker, InFlightBudget(slots=1, queue_s=5), wait_s=1, probe=probe)
    await runner.budget.acquire()  # the probe will wait for this slot
    with pytest.raises(HafAiError):
        await as_client("u", runner.run("q", fetcher([], "q"), lambda r: None))
    await asyncio.sleep(0.01)
    assert runner._probe_task is not None and breaker._probing
    runner._probe_task.cancel()
    await until(lambda: not breaker._probing)
    clock.now += PROBE_RETRY_S
    assert breaker.probe_due()


# --- through the server --------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """The server's breaker on a fake clock; searches over 1 s (real time) are slow."""
    fake = Clock()
    monkeypatch.setattr(server, "CircuitBreaker", functools.partial(CircuitBreaker, slow_s=1.0, clock=fake))
    return fake


async def test_a_client_sending_slow_queries_does_not_stop_another(clock, make_server, node) -> None:
    srv = make_server()
    evil = [f"slow query {i}" for i in range(6)]
    node.search_delays = dict.fromkeys(evil, 1.5)  # slow: over 1 s

    async def evil_search(i: int) -> Any:
        return await as_client("evil", srv.call_tool("search_posts", {"query": evil[i]}))

    async def good_search(i: int) -> Any:
        return await as_client("good", srv.call_tool("search_posts", {"query": f"fine {i}"}))

    first = asyncio.create_task(evil_search(0))
    await until(lambda: evil[0] in node.search_queries)
    # While evil's slow search runs: evil cannot start another; good searches freely.
    during = [await evil_search(1)] + [await good_search(i) for i in range(5)]
    assert "evil" in srv_clients(srv)  # still running
    assert "already has a search running" in message(during[0])
    assert not any(r.is_error for r in during[1:])
    assert not (await first).is_error  # slow, but answered: strike 1
    assert not (await evil_search(2)).is_error  # strike 2: evil is paused
    later = [await evil_search(i) for i in (3, 4, 5)] + [await good_search(i) for i in range(5, 10)]
    assert all("this client" in message(r) for r in later[:3])
    assert not any(r.is_error for r in later[3:])
    assert evil[1] not in node.search_queries and not set(evil[3:]) & set(node.search_queries)
    assert payload(await srv.call_tool("node_status", {}))["search_breaker"] == "closed"


def srv_clients(srv: Any) -> set[str]:
    return srv._haf_ai_searches._clients


async def test_a_failing_hivesense_is_backed_off_then_probed_back(clock, make_server, node) -> None:
    srv = make_server()
    node.search_error = (500, "embedding server error")
    failed = [await as_client(c, srv.call_tool("search_posts", {"query": f"q {c}"})) for c in "abc"]
    assert {error_code(r) for r in failed} == {"source_unavailable"}
    paused = await as_client("d", srv.call_tool("search_posts", {"query": "q d"}))
    assert error_code(paused) == "busy" and "search is paused" in message(paused)
    assert payload(await srv.call_tool("node_status", {}))["search_breaker"] == "open"
    user_queries = len(node.search_queries)

    clock.now += 60  # probe due; HiveSense still failing: the probe reopens it for 120 s
    assert error_code(await as_client("e", srv.call_tool("search_posts", {"query": "q e"}))) == "busy"
    await until(lambda: not srv._haf_ai_searches.breaker._probing)
    probes = node.search_queries[user_queries:]
    assert len(probes) == 1 and probes[0].startswith(server.PROBE_QUERY)
    clock.now += 119
    assert payload(await srv.call_tool("node_status", {}))["search_breaker"] == "open"

    node.search_error = None  # HiveSense recovers; the next probe closes it
    clock.now += 1
    assert error_code(await as_client("f", srv.call_tool("search_posts", {"query": "q f"}))) == "busy"
    await until(lambda: payload_state(srv) == "closed")
    probes = node.search_queries[user_queries:]
    assert len(probes) == 2 and probes[0] != probes[1]  # a new URL each time: no cache answers it
    assert all(q.startswith(server.PROBE_QUERY) for q in probes)
    ok = await as_client("g", srv.call_tool("search_posts", {"query": "q g"}))
    assert not ok.is_error and node.search_queries[-1] == "q g"


def payload_state(srv: Any) -> str:
    return srv._haf_ai_searches.breaker.state


async def test_the_probe_asks_what_a_user_search_asks_for_fewer_posts(clock, make_server, node) -> None:
    srv = make_server(observer="hive.blog", breaker_clients=2)
    node.search_error = (500, "down")
    for c in "ab":
        await as_client(c, srv.call_tool("search_posts", {"query": f"q {c}"}))
    node.search_error = None
    clock.now += 60
    await as_client("c", srv.call_tool("search_posts", {"query": "q c"}))
    await until(lambda: payload_state(srv) == "closed")
    user, probe = node.raw_search_params[0], node.raw_search_params[-1]
    assert probe["q"].startswith(server.PROBE_QUERY)
    assert {k: v for k, v in probe.items() if k not in ("q", "result_limit", "full_posts")} == {
        k: v for k, v in user.items() if k not in ("q", "result_limit", "full_posts")
    }
    assert probe["result_limit"] == probe["full_posts"] == "5"
    assert user["result_limit"] == user["full_posts"] == "40"


async def test_a_probe_answered_with_the_wrong_shape_does_not_close(clock, make_server, node) -> None:
    srv = make_server(breaker_clients=2)
    node.search_error = (500, "down")
    for c in "ab":
        await as_client(c, srv.call_tool("search_posts", {"query": f"q {c}"}))
    assert payload_state(srv) == "open"
    node.search_error = None
    node.search = {"not": "a list"}
    clock.now += 60
    await as_client("c", srv.call_tool("search_posts", {"query": "q c"}))
    await until(lambda: not srv._haf_ai_searches.breaker._probing)
    assert node.search_queries[-1].startswith(server.PROBE_QUERY)  # the probe ran, and failed
    assert payload_state(srv) == "open"


# --- HTTP mode: the client key and the search rate limit -----------------------------------------


def search(client: TestClient, request_id: int, query: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "search_posts", "arguments": {"query": query}},
    }
    resp = client.post("/mcp", json=body, headers={**HEADERS, **(headers or {})})
    assert resp.status_code == 200, resp.text
    return resp.json()


def code_of(reply: dict[str, Any]) -> str:
    result = reply["result"]
    return result["structuredContent"]["error"]["code"] if result.get("isError") else "ok"


PROXY = {"peer": "10.0.0.2", "trusted_proxies": ("10.0.0.2",)}


@pytest.mark.usefixtures("no_recent_pool")
def test_http_clients_are_counted_apart() -> None:
    node = FakeNode()
    node.search_error = (500, "embedding server error")
    with make_client(node, **PROXY) as client:
        a = [search(client, i, f"a{i}", {"X-Real-IP": "198.51.100.1"}) for i in range(3)]
        b = search(client, 9, "b", {"X-Real-IP": "198.51.100.2"})
    # a is paused after its own two failures; b's search still reaches HiveSense.
    assert [code_of(r) for r in a] == ["source_unavailable", "source_unavailable", "busy"]
    assert code_of(b) == "source_unavailable" and node.search_queries == ["a0", "a1", "b"]


def test_search_has_its_own_per_client_limit() -> None:
    with make_client(FakeNode(), **PROXY, search_rate_limit_per_min=2) as client:
        a = [search(client, i, f"a{i}", {"X-Real-IP": "198.51.100.1"}) for i in range(3)]
        status_call = {"name": "node_status", "arguments": {}}
        other_tool = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": status_call},
            headers={**HEADERS, "X-Real-IP": "198.51.100.1"},
        ).json()
        b = search(client, 9, "b", {"X-Real-IP": "198.51.100.2"})
    assert [code_of(r) for r in a] == ["ok", "ok", "rate_limited"]
    assert "too many searches" in a[2]["result"]["structuredContent"]["error"]["message"]
    assert code_of(other_tool) == "ok" and code_of(b) == "ok"


def test_similar_posts_counts_as_a_search() -> None:
    similar = {"name": "similar_posts", "arguments": {"author": ROOT[0], "permlink": ROOT[1]}}
    with make_client(FakeNode(), **PROXY, search_rate_limit_per_min=2) as client:
        first = search(client, 1, "a", {"X-Real-IP": "198.51.100.1"})
        replies = [
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": similar},
                headers={**HEADERS, "X-Real-IP": "198.51.100.1"},
            ).json()
            for i in (2, 3)
        ]
    assert [code_of(r) for r in (first, *replies)] == ["ok", "ok", "rate_limited"]
    assert "too many searches" in replies[1]["result"]["structuredContent"]["error"]["message"]


def test_a_tool_name_of_the_wrong_type_is_still_charged() -> None:
    # A list name raised in the search-tools test, and the limiter served such calls unmetered.
    with make_client(FakeNode(), **PROXY, rate_limit_per_min=1) as client:
        replies = [
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": ["x"]}},
                headers={**HEADERS, "X-Real-IP": "198.51.100.1"},
            ).json()
            for i in (1, 2)
        ]
    assert code_of(replies[1]) == "rate_limited"


def test_searches_refused_per_client_do_not_spend_the_global_limit() -> None:
    limits = {"search_rate_limit_per_min": 1, "global_rate_limit_per_min": 3}
    with make_client(FakeNode(), **PROXY, **limits) as client:
        refused = [search(client, i, f"a{i}", {"X-Real-IP": "198.51.100.1"}) for i in range(4)]
        others = [search(client, 10 + i, f"b{i}", {"X-Real-IP": f"198.51.100.{10 + i}"}) for i in range(2)]
    assert [code_of(r) for r in refused] == ["ok"] + ["rate_limited"] * 3
    assert [code_of(r) for r in others] == ["ok", "ok"]  # 3 global tokens: a0, b0, b1


def test_a_cache_size_below_one_is_one(monkeypatch) -> None:
    from haf_ai.config import Settings

    monkeypatch.setenv("HAF_AI_CACHE_MAX_ENTRIES", "-1")
    assert Settings.from_env().cache_max_entries == 1


def test_search_control_defaults(monkeypatch) -> None:
    from haf_ai.config import Settings

    for name in ("SEARCH_RATE_LIMIT_PER_MIN", "BREAKER_CLIENTS", "RATE_LIMIT_PER_MIN"):
        monkeypatch.delenv(f"HAF_AI_{name}", raising=False)
    s = Settings.from_env()
    assert (s.search_rate_limit_per_min, s.breaker_clients, s.rate_limit_per_min) == (10, 3, 60)
    monkeypatch.setenv("HAF_AI_BREAKER_CLIENTS", "1")
    assert Settings.from_env().breaker_clients == 2


def test_ipv6_clients_count_once_per_48_towards_the_quorum() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_clients=2, clock=clock)
    for i in range(5):  # five /64s of one /48
        breaker.record(f"2001:db8:1:{i}::/64", ok=False, elapsed_s=1)
    assert breaker.state == "closed"
    breaker.record("2001:db8:2::/64", ok=False, elapsed_s=1)
    assert breaker.state == "open"


def test_outcomes_from_before_the_breaker_last_changed_do_not_count() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60)
    started = breaker.epoch - 1  # these searches started before it opened
    clock.now += 60
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=1)
    assert breaker.state == "closed"
    for client in "cde":  # they end now, slow or failed
        breaker.record(client, ok=False, elapsed_s=1, epoch=started)
    assert breaker.state == "closed"
    # The clients themselves are still charged: two strikes pause c.
    breaker.record("c", ok=False, elapsed_s=1, epoch=breaker.epoch)
    busy_after(lambda: breaker.admit("c"))
    for client in "fg":  # searches of the current epoch still open it
        breaker.record(client, ok=False, elapsed_s=1, epoch=breaker.epoch)
    assert breaker.state == "open"


@pytest.mark.parametrize("per_client", [20, 0])
def test_busy_clients_cannot_use_the_global_reserve(monkeypatch, per_client) -> None:
    monkeypatch.setattr(web, "LIGHT_CALLS_PER_MIN", 3.0)
    limits = {"rate_limit_per_min": per_client, "global_rate_limit_per_min": 10}
    heavy = {"X-Real-IP": "198.51.100.1"}
    with make_client(FakeNode(), **PROXY, **limits) as client:
        codes = [code_of(search(client, i, f"h{i}", heavy)) for i in range(10)]
        light = code_of(search(client, 99, "light", {"X-Real-IP": "198.51.100.2"}))
    # 10 global tokens, 2 of them reserved: the busy client is light for its first 3 calls,
    # then stops at the reserve; a light client still gets in, with or without a per-client limit.
    assert codes[:8] == ["ok"] * 8 and set(codes[8:]) == {"rate_limited"}
    assert light == "ok"


def test_a_client_pacing_just_under_its_limit_is_not_light() -> None:
    clock = Clock()
    recent = web.RecentCalls(clock)
    for _ in range(600):  # one call every 1.05 s for ten minutes: under a 60/min bucket
        rate = recent.add("198.51.100.1")
        clock.now += 1.05
    assert rate > 50 > web.LIGHT_CALLS_PER_MIN
    for _ in range(20):  # four a minute stays light
        rate = recent.add("198.51.100.2")
        clock.now += 15
    assert rate < web.LIGHT_CALLS_PER_MIN


def test_ipv6_clients_share_one_recent_rate_per_48() -> None:
    clock = Clock()
    recent = web.RecentCalls(clock)
    rates = [recent.add(f"2001:db8:1:{i}::/64") for i in range(20)]
    assert rates[-1] > web.LIGHT_CALLS_PER_MIN
    assert recent.add("2001:db8:2::/64") <= web.LIGHT_CALLS_PER_MIN


def test_outcomes_of_searches_started_while_open_do_not_count_after_it_closes() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60)
    started = breaker.epoch  # while open
    clock.now += 60
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=1)
    for client in "cde":
        breaker.record(client, ok=False, elapsed_s=1, epoch=started)
    assert breaker.state == "closed"


def test_a_stale_success_does_not_clear_the_current_failures() -> None:
    clock = Clock()
    breaker = opened(clock, reset_s=60)
    old = breaker.epoch
    clock.now += 60
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=1)
    breaker.record("c", ok=False, elapsed_s=1, epoch=breaker.epoch)
    breaker.record("z", ok=True, elapsed_s=1, epoch=old)  # began before the close
    breaker.record("d", ok=False, elapsed_s=1, epoch=breaker.epoch)
    assert breaker.state == "open"


async def test_the_runner_charges_a_search_to_the_epoch_it_started_in() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_clients=2, reset_s=60, clock=clock)
    runner = SearchRunner(breaker, InFlightBudget(slots=2, queue_s=0.1), wait_s=5)
    gate = asyncio.Event()

    async def failing() -> Any:
        await gate.wait()
        raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "down")

    task = asyncio.create_task(as_client("x", runner.run("k", failing, lambda r: None)))
    await asyncio.sleep(0.01)
    breaker.record("a", ok=False, elapsed_s=1)
    breaker.record("b", ok=False, elapsed_s=1)  # opens
    clock.now += 60
    breaker.start_probe()
    breaker.end_probe("ok", elapsed_s=1)  # closes
    gate.set()
    with pytest.raises(HafAiError):
        await task
    breaker.record("y", ok=False, elapsed_s=1)
    # x's failure began before the breaker changed: only y counts, one client is no quorum.
    assert breaker.state == "closed"


def test_the_cache_holds_200_results_by_default(monkeypatch) -> None:
    from haf_ai.config import Settings

    monkeypatch.delenv("HAF_AI_CACHE_MAX_ENTRIES", raising=False)
    assert Settings.from_env().cache_max_entries == 200
