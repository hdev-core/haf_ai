"""Load controls for the embedding-backed search (plan Appendix B, "Embedding load controls").

HiveSense's search embeds the query on a CPU-bound model shared with live human search, so
HAF AI caches results, limits how many searches are in flight and stops calling when the
search path is failing or slow.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from .errors import ErrorCode, HafAiError


class TTLCache:
    """A small in-process cache: entries expire after ttl_s, the oldest go past max_entries."""

    def __init__(self, ttl_s: float, max_entries: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self._clock = clock
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()

    def get(self, key: Any) -> Any | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        expires, value = entry
        if self._clock() >= expires:
            del self._data[key]
            return None
        self._data.move_to_end(key)
        return value

    def put(self, key: Any, value: Any) -> None:
        self._data[key] = (self._clock() + self.ttl_s, value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)


class CircuitBreaker:
    """Stops unfiltered searches while the search path is failing or slow.

    It opens after `trip_after` consecutive failures, a call that took longer than `slow_s`
    counting as one, and half-opens after `reset_s`: one trial call goes through, and its
    outcome closes or reopens it.
    """

    def __init__(
        self,
        *,
        trip_after: int = 2,
        slow_s: float = 10.0,
        reset_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.trip_after = trip_after
        self.slow_s = slow_s
        self.reset_s = reset_s
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._trial_running = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._clock() - self._opened_at >= self.reset_s:
            return "half_open"
        return "open"

    def before_call(self) -> bool:
        """Admit a call or raise `busy`. True when the call is the half-open trial: only that
        call may give the trial back (abandon)."""
        state = self.state
        if state == "open" or (state == "half_open" and self._trial_running):
            assert self._opened_at is not None
            retry = max(1, int(self.reset_s - (self._clock() - self._opened_at)))
            raise HafAiError(
                ErrorCode.BUSY, "search is paused after repeated slow or failed calls", retry_after_s=retry
            )
        if state == "half_open":
            self._trial_running = True
            return True
        return False

    def abandon(self, trial: bool) -> None:
        """The call admitted by before_call() told nothing about the upstream (no slot, a refused
        query, a cancelled caller). If it was the trial, the trial is given back; any other
        call (one admitted before the breaker opened) leaves the running trial alone."""
        if trial:
            self._trial_running = False

    def record(self, *, ok: bool, elapsed_s: float) -> None:
        """An upstream outcome: `ok` is False only for the upstream failing (unreachable, 5xx,
        timeout). A slow success counts as a failure. Any call's outcome is evidence, so it
        moves the state (and ends a trial) whichever call it came from."""
        self._trial_running = False
        if ok and elapsed_s <= self.slow_s:
            self._failures = 0
            self._opened_at = None
            return
        self._failures += 1
        if self._opened_at is not None or self._failures >= self.trip_after:
            self._opened_at = self._clock()


class InFlightBudget:
    """At most `slots` embedding-backed calls at once; a caller waits at most `queue_s`.

    The node's HAProxy budget backend is the real limit (plan Appendix B, item 2); this keeps
    one HAF AI replica from filling it on its own, and answers `busy` instead of queueing.
    """

    def __init__(self, slots: int = 2, queue_s: float = 2.0) -> None:
        self.slots = slots
        self.queue_s = queue_s
        self._sem = asyncio.Semaphore(slots)

    async def acquire(self) -> None:
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self.queue_s)
        except TimeoutError:
            raise HafAiError(ErrorCode.BUSY, "the search budget is full", retry_after_s=5) from None

    def release(self) -> None:
        self._sem.release()


log = logging.getLogger("haf_ai.controls")


class SearchRunner:
    """Runs embedding-backed searches so that the load controls hold for the upstream's work,
    not just the caller's wait (plan Appendix B, items 2-4):

    - one search per key at a time: identical concurrent misses share it (single flight);
    - the search runs as its own task holding a budget slot until the upstream request really
      ends. HiveSense keeps retrying the embedding server after a caller gives up (up to about
      165 s: three attempts of 30, 60 and 60 s plus backoff), so the slot is not freed at the
      caller's timeout;
    - the caller waits at most `wait_s`; a search still running answers `busy`, and its result,
      when it comes, still fills the cache through `on_result`;
    - the breaker judges upstream outcomes only: a refused query (4xx) or a caller cancelling
      is not a failure of the search path.
    """

    def __init__(self, breaker: CircuitBreaker, budget: InFlightBudget, *, wait_s: float) -> None:
        self.breaker = breaker
        self.budget = budget
        self.wait_s = wait_s
        self._running: dict[Any, asyncio.Task[Any]] = {}

    async def run(
        self,
        key: Any,
        fetch: Callable[[], Awaitable[Any]],
        on_result: Callable[[Any], None],
        lookup: Callable[[], Any] | None = None,
    ) -> Any:
        """The result of fetch() for `key`, shared with any caller already waiting on it.
        `lookup` reads the cache: a search that finished while this caller waited for a slot
        is not run again."""
        task = self._running.get(key)
        if task is None:
            trial = self.breaker.before_call()
            try:
                await self.budget.acquire()
            except BaseException:
                self.breaker.abandon(trial)
                raise
            # Waiting for the slot let other callers run: the same search may have started,
            # or finished into the cache, meanwhile.
            task = self._running.get(key)
            found = lookup() if task is None and lookup is not None else None
            if task is not None or found is not None:
                self.budget.release()
                self.breaker.abandon(trial)
                if task is None:
                    return found
            else:
                task = asyncio.create_task(self._work(key, fetch, on_result, trial))
                task.add_done_callback(self._retrieve)
                self._running[key] = task
        assert task is not None
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=self.wait_s)
        except TimeoutError:
            raise HafAiError(
                ErrorCode.BUSY, "the search is still running; ask again shortly", retry_after_s=10
            ) from None

    async def _work(
        self, key: Any, fetch: Callable[[], Awaitable[Any]], on_result: Callable[[Any], None], trial: bool
    ) -> Any:
        started = time.monotonic()
        try:
            result = await fetch()
        except HafAiError as exc:
            if exc.code is ErrorCode.SOURCE_UNAVAILABLE:
                self.breaker.record(ok=False, elapsed_s=time.monotonic() - started)
            else:
                self.breaker.abandon(trial)
            raise
        except BaseException:
            self.breaker.abandon(trial)
            raise
        else:
            self.breaker.record(ok=True, elapsed_s=time.monotonic() - started)
            on_result(result)
            return result
        finally:
            self.budget.release()
            # Only this task's own entry: a later search for the key may have replaced it.
            if self._running.get(key) is asyncio.current_task():
                del self._running[key]

    @staticmethod
    def _retrieve(task: asyncio.Task[Any]) -> None:
        # A search nobody waits for any more: read its exception so it is not logged as lost.
        if not task.cancelled() and task.exception() is not None:
            log.debug("an abandoned search failed: %s", task.exception())
