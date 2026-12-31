"""Large stake moves of the last month, collected in the background from HAfAH.

HAfAH serves the operations of at most 2,000 blocks (100 minutes) a call and cannot sort them by
size, so a week would be a hundred calls: too slow for a question. Past blocks do not change, so
each is read once, newest first, and only the large moves are kept in memory.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .errors import ErrorCode, HafAiError
from .upstream import Upstreams

APP = "hafah-api"
KINDS = ("matured", "power_up", "power_down")
# By name in the answers: the numbers of virtual operations move when the chain gets a new operation, and
# another operation than these is then an error, not a smaller report.
_KIND_OF = {
    "withdraw_vesting_operation": "power_down",
    "delayed_voting_operation": "matured",
    "transfer_to_vesting_completed_operation": "power_up",
}
_OPS = "4,70,77"  # the same three, by number
# The last days a question can reach back, today included; a day more is kept, for the start of the first.
DAYS = 30
SPAN_BLOCKS = 2_000  # HAfAH's own limit
PAGE_SIZE = 1_000
BLOCKS_PER_DAY = 28_800
PARALLEL = 2  # of these calls at once: the node's users come first
REFRESH_S = 300.0
RETRY_S = 60.0  # after a failure; doubled up to REFRESH_S while it lasts
IDLE_S = 1_800.0  # a collection that a question started ends when none followed for this long
STALE_AFTER = timedelta(hours=1)
# The newest blocks are left for the next round: HAfAH's API may be a few behind its sync status.
TIP_BLOCKS = 10
BLOCK_S = 3
# Smaller moves are not kept (about 600 HP). Every power-down is: it ends the one before it.
KEPT_VESTS = 1_000_000 * 10**6

log = logging.getLogger("haf_ai.stakes")


@dataclass(frozen=True)
class Move:
    kind: str
    account: str
    at: datetime
    block: int
    id: int  # the operation's: tells the order within a block
    vests: int  # millionths; 0 for a power-down that was stopped
    hive: float | None = None  # what was powered up
    sender: str = ""  # who powered it up


def _move(row: dict[str, Any]) -> Move:
    op, value = row["op"], row["op"]["value"]
    kind = _KIND_OF[op["type"]]
    at, block, op_id = datetime.fromisoformat(row["timestamp"]), row["block"], int(row["operation_id"])
    if kind == "matured":
        return Move(kind, value["voter"], at, block, op_id, int(value["votes"]))
    if kind == "power_down":
        return Move(kind, value["account"], at, block, op_id, int(value["vesting_shares"]["amount"]))
    return Move(
        kind, value["to_account"], at, block, op_id, int(value["vesting_shares_received"]["amount"]),
        int(value["hive_vested"]["amount"]) / 1000, value["from_account"],
    )


class StakeMoves:
    def __init__(self, up: Upstreams) -> None:
        self._up = up
        self._task: asyncio.Task[None] | None = None
        self._moves: list[Move] = []
        # Read without a gap: the blocks from _first to _last, which reach back to _since.
        self._first = self._last = 0
        self._since: datetime | None = None
        self._as_of: datetime | None = None
        self._error: HafAiError | None = None
        self._keep = False
        self._asked = 0.0

    def start(self, *, keep: bool = False) -> None:
        """`keep`: go on without questions, until stop()."""
        self._keep = self._keep or keep
        if self._task is None or self._task.done():
            self._as_of = None  # what is kept may be old by now
            self._task = asyncio.create_task(self._run())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        delay = RETRY_S
        while self._keep or time.monotonic() - self._asked < IDLE_S:
            try:
                await self._collect()
                self._error, delay = None, RETRY_S
                await asyncio.sleep(REFRESH_S)
                continue
            except HafAiError as exc:
                error = exc
            except Exception as exc:
                error = HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{APP} returned an unexpected shape")
                error.__cause__ = exc
            # Once, not at every try of a long outage.
            if self._error is None or self._error.message != error.message:
                log.warning("stake moves: %s", error.message, exc_info=error.__cause__)
            self._error = error
            await asyncio.sleep(delay)
            delay = min(2 * delay, REFRESH_S)

    async def _collect(self) -> None:
        sync = await self._up.report(APP, "/sync-status", {})
        head = sync["last_block_num"] - TIP_BLOCKS
        as_of = datetime.fromisoformat(sync["last_block_time"]) - timedelta(seconds=TIP_BLOCKS * BLOCK_S)
        oldest = as_of - timedelta(days=DAYS + 1)
        if not self._last:
            self._first, self._last = head + 1, head
        # What is new first, up from the last block read.
        new = [(s, min(s + SPAN_BLOCKS - 1, head)) for s in range(self._last + 1, head + 1, SPAN_BLOCKS)]
        for i in range(0, len(new), PARALLEL):
            spans = new[i:i + PARALLEL]
            for (_, last), (moves, _) in zip(spans, await self._read(spans), strict=True):
                self._moves += moves
                self._last = last
        self._as_of = as_of
        # Then back in time, on the first run or where one was cut off. Days are counted by the clock,
        # as a missed block takes time too; the blocks bound it if there is nothing to read a time from.
        # Not while the node is behind what was read before: it would answer without the blocks it lacks.
        last_start = max(1, head - (DAYS + 3) * BLOCKS_PER_DAY)
        while last_start < self._first <= head + 1 and (self._since is None or self._since > oldest):
            spans, first = [], self._first
            while first > last_start and len(spans) < PARALLEL:
                # From fixed blocks, so that the node's cache can answer after a restart.
                start = (first - 2) // SPAN_BLOCKS * SPAN_BLOCKS + 1
                spans.append((start, first - 1))
                first = start
            for (start, _), (moves, since) in zip(spans, await self._read(spans), strict=True):
                self._moves += moves
                self._first, self._since = start, since or self._since
        self._moves = [m for m in self._moves if m.at >= oldest]
        if self._since:
            self._since = max(self._since, oldest)

    async def _read(self, spans: Iterable[tuple[int, int]]) -> list[tuple[list[Move], datetime | None]]:
        return await asyncio.gather(*(self._span(first, last) for first, last in spans))

    async def _span(self, first: int, last: int) -> tuple[list[Move], datetime | None]:
        """The large moves in these blocks, and the time of the first operation read there."""
        params: dict[str, Any] = {
            "operation-types": _OPS, "from-block": first, "to-block": last, "page-size": PAGE_SIZE,
        }
        rows: list[dict[str, Any]] = []
        while True:
            data = await self._up.report(APP, "/operations", params)
            rows += data["ops"]
            following = int(data["next_operation_begin"] or 0)
            if not following:
                break
            params = {**params, "operation-begin": following}
        if unknown := {row["op"]["type"] for row in rows} - _KIND_OF.keys():
            raise ValueError(f"operations not asked for: {unknown}")
        moves, wrong = [], []
        for row in rows:
            try:
                moves.append(_move(row))
            except (KeyError, TypeError, ValueError) as exc:
                wrong.append(exc)
        if wrong and not moves:  # not one odd row: the shape has changed
            raise wrong[0]
        if wrong:
            log.warning("stake moves: blocks %d-%d: %d operations left out: %r", first, last, len(wrong), wrong[0])
        return (
            [m for m in moves if m.vests >= KEPT_VESTS or m.kind == "power_down"],
            min((m.at for m in moves), default=None),
        )

    def covering(self, since: datetime, now: datetime) -> tuple[list[Move], datetime]:
        """Every large move from `since` on, and the time they are complete to; starts the collection."""
        if not self._up.settings.hafah_url:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{APP} is not configured")
        self._asked = time.monotonic()
        self.start()
        if self._as_of and now - self._as_of > STALE_AFTER:
            behind = f"{APP} is behind: its newest block is of {self._as_of.isoformat()}Z"
            raise self._error or HafAiError(ErrorCode.STALE, behind)
        if self._as_of and self._since and self._since <= since <= self._as_of:
            return self._moves, self._as_of
        if self._error:
            raise self._error
        raise HafAiError(ErrorCode.BUSY, "still collecting the stake moves of these days", retry_after_s=60)
