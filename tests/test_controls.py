"""The load controls on a fake clock."""

from __future__ import annotations

import pytest

from haf_ai.controls import CircuitBreaker, InFlightBudget, SearchRunner, TTLCache
from haf_ai.errors import ErrorCode, HafAiError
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


def test_breaker_opens_on_two_failures_then_half_opens_for_one_trial() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_after=2, slow_s=10, reset_s=60, clock=clock)
    breaker.before_call()
    breaker.record(ok=False, elapsed_s=1)
    assert breaker.state == "closed"
    breaker.before_call()
    breaker.record(ok=True, elapsed_s=11)  # slow counts as a failure
    assert breaker.state == "open"
    with pytest.raises(HafAiError) as exc:
        breaker.before_call()
    assert exc.value.code is ErrorCode.BUSY and exc.value.retry_after_s == 60

    clock.now += 60
    assert breaker.state == "half_open"
    breaker.before_call()  # the one trial
    with pytest.raises(HafAiError):
        breaker.before_call()  # a second caller during the trial is refused
    breaker.record(ok=True, elapsed_s=1)
    assert breaker.state == "closed"


def test_breaker_failed_trial_reopens() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_after=2, slow_s=10, reset_s=60, clock=clock)
    for _ in range(2):
        breaker.before_call()
        breaker.record(ok=False, elapsed_s=1)
    clock.now += 60
    breaker.before_call()
    breaker.record(ok=False, elapsed_s=1)
    assert breaker.state == "open"


def test_breaker_success_resets_the_failure_count() -> None:
    breaker = CircuitBreaker(trip_after=2, clock=Clock())
    breaker.record(ok=False, elapsed_s=1)
    breaker.record(ok=True, elapsed_s=1)
    breaker.record(ok=False, elapsed_s=1)
    assert breaker.state == "closed"


async def test_a_refused_trial_gives_the_half_open_slot_back() -> None:
    clock = Clock()
    breaker = CircuitBreaker(trip_after=1, reset_s=60, clock=clock)
    breaker.record(ok=False, elapsed_s=1)
    clock.now += 60
    runner = SearchRunner(breaker, InFlightBudget(slots=1, queue_s=0.1), wait_s=1)

    async def refused() -> None:
        raise HafAiError(ErrorCode.INVALID_ARGUMENT, "bad query")

    with pytest.raises(HafAiError):
        await runner.run("q", refused, lambda _: None)
    # A refused query says nothing about the upstream: the next caller gets the trial.
    assert breaker.state == "half_open"
    found: list[int] = []

    async def ok() -> int:
        return 7

    assert await runner.run("q", ok, found.append) == 7
    assert breaker.state == "closed" and found == [7]


def test_ids_reject_a_trailing_newline() -> None:
    assert not is_post_id("alice\n", "post")
    assert not is_post_id("alice", "post\n")
    assert is_post_id("alice", "post")
