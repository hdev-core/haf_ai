"""Load controls for the embedding-backed search (plan Appendix B, "Embedding load controls").

HiveSense's search embeds the query on a CPU-bound model shared with live human search, so
HAF AI caches results, limits how many searches are in flight (in all and per client) and
backs off when the search path is failing or slow, without letting one client pause search
for everyone.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from .errors import ErrorCode, HafAiError

log = logging.getLogger("haf_ai.controls")

# The client a tool call comes from: in HTTP mode the rate limiter's bucket (an IPv4 address,
# an IPv6 /64, or the shared bucket of trusted-proxy requests without a valid X-Real-IP), set
# per request by web.RateLimitMiddleware; in stdio mode the one local user.
CLIENT: ContextVar[str] = ContextVar("haf_ai_client", default="local")

# Clients the breaker keeps state for at once; the oldest go first (as the rate limiter's).
MAX_CLIENTS = 50_000
# Seconds before a probe that found no free slot (or was cancelled) is tried again.
PROBE_RETRY_S = 5.0
# The breaker counts IPv6 clients per /48 towards opening for everyone: one site is usually given
# a /48, which holds 65,536 of the rate limiter's /64 buckets.
QUORUM_IPV6_PREFIX = 48


def quorum_key(client: str) -> str:
    """The identity a client counts as towards opening the breaker for everyone."""
    try:
        network = ipaddress.ip_network(client, strict=False)
    except ValueError:
        return client
    if network.version == 6 and network.prefixlen > QUORUM_IPV6_PREFIX:
        return str(network.supernet(new_prefix=QUORUM_IPV6_PREFIX))
    return client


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


def _busy(message: str, retry_s: float) -> HafAiError:
    return HafAiError(ErrorCode.BUSY, message, retry_after_s=max(1, int(retry_s + 0.999)))


class CircuitBreaker:
    """Backs off from a failing or slow search path, per client first and for everyone only
    when several clients see it.

    A search counts as bad when the upstream failed (unreachable, 5xx, timeout) or answered
    after more than `slow_s`; its outcome is charged to the client that started it.
    - A client with `client_trip_after` bad searches in a row (within `window_s`) is paused
      alone for `client_pause_s`.
    - The breaker opens for everyone when `trip_clients` (2 or more) distinct clients had a bad
      search within `window_s` with no good one since. A single client, the one local stdio user,
      or the shared bucket of headerless proxy requests cannot open it on its own; IPv6 clients
      count once per /48 (quorum_key).
    - Once open, only HAF AI's own probe search (SearchRunner) closes it. A probe is due `wait`
      seconds after opening, and starts with the next search call. A bad probe doubles the wait,
      up to `max_reset_s`. Users' searches are refused while it is open, and outcomes of searches
      started before it last opened or closed count only against their own client, so users'
      slow queries cannot keep it shut or reopen it as soon as it closes.
    - The wait outlives a close: reopening within `max_reset_s` of the last close doubles it
      again, so clients that reopen it as soon as it closes meet ever longer pauses. After
      `max_reset_s` closed it is back to `reset_s`.
    """

    def __init__(
        self,
        *,
        trip_clients: int = 3,
        client_trip_after: int = 2,
        slow_s: float = 10.0,
        window_s: float = 120.0,
        client_pause_s: float = 60.0,
        reset_s: float = 60.0,
        max_reset_s: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if trip_clients < 2:
            raise ValueError("trip_clients must be 2 or more: one client must not pause search for everyone")
        self.trip_clients = trip_clients
        self.client_trip_after = client_trip_after
        self.slow_s = slow_s
        self.window_s = window_s
        self.reset_s = reset_s
        self.max_reset_s = max_reset_s
        self._clock = clock
        self._strikes = TTLCache(window_s, MAX_CLIENTS, clock)  # client -> bad searches in a row
        self._paused = TTLCache(client_pause_s, MAX_CLIENTS, clock)  # client -> paused until
        self._failing: OrderedDict[str, float] = OrderedDict()  # client -> its last bad search
        self._open = False
        self._probe_at = 0.0  # while open: when a probe may start
        self._wait = reset_s
        self._closed_at: float | None = None
        self._probing = False
        # Bumped whenever the breaker opens or closes: a search records the epoch it started in.
        self.epoch = 0

    @property
    def state(self) -> str:
        if not self._open:
            return "closed"
        return "half_open" if self._clock() >= self._probe_at else "open"

    def probe_due(self) -> bool:
        return self.state == "half_open" and not self._probing

    def admit(self, client: str) -> None:
        """Raise `busy` unless `client` may start a search now."""
        now = self._clock()
        if self._open:
            left = self._probe_at - now
            raise _busy("search is paused: the search service is failing or slow", left if left > 0 else 5)
        until = self._paused.get(client)
        if until is not None:
            raise _busy("search is paused for this client after its slow or failed searches", until - now)

    def record(self, client: str, *, ok: bool, elapsed_s: float, epoch: int | None = None) -> None:
        """A user search's upstream outcome; `ok` is False only for the upstream failing.
        `epoch`: self.epoch when the search started (None: now)."""
        now = self._clock()
        current = epoch is None or epoch == self.epoch
        if ok and elapsed_s <= self.slow_s:
            self._strikes.put(client, 0)
            if current:
                self._failing.clear()
            return
        strikes = (self._strikes.get(client) or 0) + 1
        if strikes >= self.client_trip_after:
            self._paused.put(client, now + self._paused.ttl_s)
            strikes = 0
        self._strikes.put(client, strikes)
        if self._open or not current:
            return
        voter = quorum_key(client)
        self._failing[voter] = now
        self._failing.move_to_end(voter)  # oldest first, so the window prune can stop early
        while self._failing and now - next(iter(self._failing.values())) > self.window_s:
            self._failing.popitem(last=False)
        if len(self._failing) >= self.trip_clients:
            recent = self._closed_at is not None and now - self._closed_at < self.max_reset_s
            self._wait = min(self._wait * 2, self.max_reset_s) if recent else self.reset_s
            self._open, self._probe_at = True, now + self._wait
            self.epoch += 1
            self._failing.clear()
            log.warning("search breaker open for %.0f s: %d clients had slow or failed searches", self._wait,
                        self.trip_clients)

    def start_probe(self) -> None:
        self._probing = True

    def end_probe(self, verdict: str, elapsed_s: float = 0.0) -> None:
        """The probe's outcome: "ok" (closes unless slow), "bad" (doubles the wait), "later" (a
        busy upstream: wait again, not doubled) or "soon" (no slot: try again in a few seconds)."""
        self._probing = False
        if not self._open:
            return
        now = self._clock()
        if verdict == "ok" and elapsed_s <= self.slow_s:
            log.warning("search breaker closed: the probe search answered in %.1f s", elapsed_s)
            self._open, self._closed_at = False, now
            self.epoch += 1
        elif verdict == "soon":
            self._probe_at = now + PROBE_RETRY_S
        elif verdict == "later":
            self._probe_at = now + self._wait
        else:
            self._wait = min(self._wait * 2, self.max_reset_s)
            self._probe_at = now + self._wait
            log.warning("search probe failed or slow; next probe in %.0f s", self._wait)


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


class SearchRunner:
    """Runs embedding-backed searches so that the load controls hold for the upstream's work,
    not just the caller's wait (plan Appendix B, items 2-4):

    - one search per key at a time: an identical search arriving while one runs, or waits for a
      slot, joins it (single flight). Joining takes no slot and is not charged to the joiner;
    - each client starts at most one search at a time, so one client holds at most one slot;
    - the search runs as its own task holding a budget slot until the upstream request really
      ends (HiveSense retries its embedding server for up to about 165 s after a caller gives up;
      the request's own timeout is 180 s), so the slot and the client's turn are not freed at
      the caller's timeout;
    - the caller waits at most `wait_s`; a search still running answers `busy`, and its result,
      when it comes, still fills the cache through `on_result` before the key is freed;
    - the breaker judges upstream outcomes only: a refused query (4xx), a busy upstream (429)
      or a caller cancelling is not a failure of the search path. While it is open, a search
      call starts `probe` (HAF AI's own query, at most one at a time, in a budget slot).
    """

    def __init__(
        self,
        breaker: CircuitBreaker,
        budget: InFlightBudget,
        *,
        wait_s: float,
        probe: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self.breaker = breaker
        self.budget = budget
        self.wait_s = wait_s
        self.probe = probe
        self._running: dict[Any, asyncio.Task[Any]] = {}
        self._clients: set[str] = set()  # clients with a search of their own in flight
        # The running probe: held so that the event loop's weak reference is not the only one.
        self._probe_task: asyncio.Task[None] | None = None

    async def run(
        self,
        key: Any,
        fetch: Callable[[], Awaitable[Any]],
        on_result: Callable[[Any], None],
        charged_s: Callable[[Any], float | None] | None = None,
    ) -> Any:
        """The result of fetch() for `key`, shared with any caller already waiting on it.

        `charged_s(result)`: the seconds the breaker judges as this search's time, when fetch()
        does more than the one search the breaker's slow limit is meant for (None: all of it)."""
        task = self._running.get(key)
        if task is None:
            client = CLIENT.get()
            if self.probe is not None and self.breaker.probe_due():
                self.breaker.start_probe()
                self._probe_task = asyncio.create_task(self._run_probe(self.probe))
                self._probe_task.add_done_callback(self._retrieve)
            self.breaker.admit(client)
            if client in self._clients:
                raise _busy("this client already has a search running; one at a time", 10)
            # Registered before the slot is waited for: identical searches join it meanwhile.
            task = asyncio.create_task(self._work(fetch, on_result, client, charged_s))
            self._clients.add(client)
            self._running[key] = task
            task.add_done_callback(functools.partial(self._done, key, client))
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=self.wait_s)
        except TimeoutError:
            raise _busy("the search is still running; ask again shortly", 10) from None

    async def _work(
        self,
        fetch: Callable[[], Awaitable[Any]],
        on_result: Callable[[Any], None],
        client: str,
        charged_s: Callable[[Any], float | None] | None,
    ) -> Any:
        await self.budget.acquire()  # `busy` for every caller of this search when no slot frees up
        started, epoch = time.monotonic(), self.breaker.epoch
        try:
            result = await fetch()
        except HafAiError as exc:
            if exc.code is ErrorCode.SOURCE_UNAVAILABLE:
                self.breaker.record(client, ok=False, elapsed_s=time.monotonic() - started, epoch=epoch)
            raise
        else:
            charged = charged_s(result) if charged_s else None
            elapsed = time.monotonic() - started if charged is None else charged
            self.breaker.record(client, ok=True, elapsed_s=elapsed, epoch=epoch)
            on_result(result)
            return result
        finally:
            self.budget.release()

    def _done(self, key: Any, client: str, task: asyncio.Task[Any]) -> None:
        # Runs however the task ended, even cancelled before it started.
        self._clients.discard(client)
        if self._running.get(key) is task:
            del self._running[key]
        self._retrieve(task)

    async def _run_probe(self, probe: Callable[[], Awaitable[Any]]) -> None:
        verdict = "soon"  # cancelled or no slot: try again shortly
        try:
            await self.budget.acquire()
        except HafAiError:
            self.breaker.end_probe(verdict)
            return
        except BaseException:
            self.breaker.end_probe(verdict)
            raise
        started = time.monotonic()
        try:
            await probe()
            verdict = "ok"
        except HafAiError as exc:
            # A 429 says HiveSense is up but loaded; anything else means the probe, HAF AI's own
            # fixed query, does not work: a refusal (4xx) included.
            verdict = "later" if exc.code is ErrorCode.BUSY else "bad"
            if exc.code is not ErrorCode.SOURCE_UNAVAILABLE and verdict == "bad":
                log.error("the search probe was refused: %s", exc.message)
        except Exception:
            verdict = "bad"
            log.exception("the search probe failed unexpectedly")
        finally:
            elapsed = time.monotonic() - started
            self.budget.release()
            self.breaker.end_probe(verdict, elapsed)

    @staticmethod
    def _retrieve(task: asyncio.Task[Any]) -> None:
        # A search nobody waits for any more: read its exception so it is not logged as lost.
        if not task.cancelled() and task.exception() is not None:
            log.debug("an abandoned search failed: %s", task.exception())
