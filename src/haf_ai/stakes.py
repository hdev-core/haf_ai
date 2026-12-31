"""Large stake moves of the last month, collected in the background from HAfAH.

HAfAH serves the operations of at most 2,000 blocks (100 minutes) a call and cannot sort them by
size, so a week would be a hundred calls: too slow for a question. Past blocks do not change, so
each is read once, newest first, and only the large moves are kept in memory.
"""

from __future__ import annotations

import asyncio
import logging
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
# The last days a question can reach back; a day more is kept, for the start of the first.
DAYS = 30
SPAN_BLOCKS = 2_000  # HAfAH's own limit
PAGE_SIZE = 1_000
BLOCKS_PER_DAY = 28_800
PARALLEL = 2  # of these calls at once: the node's users come first
REFRESH_S = 300.0
RETRY_S = 60.0  # after a failure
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
    vests: int  # millionths; 0 for a power-down that was stopped
    hive: float | None = None  # what was powered up
    sender: str = ""  # who powered it up


def _move(row: dict[str, Any]) -> Move:
    op, at, block = row["op"], datetime.fromisoformat(row["timestamp"]), row["block"]
    kind, value = _KIND_OF[op["type"]], op["value"]
    if kind == "matured":
        return Move(kind, value["voter"], at, block, int(value["votes"]))
    if kind == "power_down":
        return Move(kind, value["account"], at, block, int(value["vesting_shares"]["amount"]))
    return Move(
        kind, value["to_account"], at, block, int(value["vesting_shares_received"]["amount"]),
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

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self._collect()
                self._error = None
            except HafAiError as exc:
                log.warning("stake moves: %s", exc.message)
                self._error = exc
            except Exception:
                log.exception("stake moves")
                self._error = HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{APP} returned an unexpected shape")
            await asyncio.sleep(RETRY_S if self._error else REFRESH_S)

    async def _collect(self) -> None:
        sync = await self._up.report(APP, "/sync-status", {})
        head = sync["last_block_num"] - TIP_BLOCKS
        as_of = datetime.fromisoformat(sync["last_block_time"]) - timedelta(seconds=TIP_BLOCKS * BLOCK_S)
        oldest = as_of - timedelta(days=DAYS + 1)
        if not self._last:
            self._first, self._last = head + 1, head
        # What is new first, up from the last block read.
        new = range(self._last + 1, head + 1, SPAN_BLOCKS)
        for i in range(0, len(new), PARALLEL):
            starts = new[i:i + PARALLEL]
            for start, (moves, _) in zip(starts, await self._read(starts, head), strict=True):
                self._moves += moves
                self._last = min(start + SPAN_BLOCKS - 1, head)
        self._as_of = as_of
        # Then back in time, on the first run or where one was cut off. Days are counted by the clock,
        # as a missed block takes time too; the blocks bound it if there is nothing to read a time from.
        last_start = max(1, head - (DAYS + 3) * BLOCKS_PER_DAY)
        while self._first > last_start and (self._since is None or self._since > oldest):
            earlier = [s for i in range(1, PARALLEL + 1) if (s := self._first - i * SPAN_BLOCKS) >= last_start]
            if not earlier:
                break
            for start, (moves, since) in zip(earlier, await self._read(earlier, head), strict=True):
                self._moves += moves
                self._first, self._since = start, since or self._since
        self._moves = [m for m in self._moves if m.at >= oldest]
        if self._since:
            self._since = max(self._since, oldest)

    async def _read(self, starts: Iterable[int], head: int) -> list[tuple[list[Move], datetime | None]]:
        return await asyncio.gather(*(self._span(s, min(s + SPAN_BLOCKS - 1, head)) for s in starts))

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
        moves = [_move(row) for row in rows]
        return (
            [m for m in moves if m.vests >= KEPT_VESTS or m.kind == "power_down"],
            min((m.at for m in moves), default=None),
        )

    def covering(self, since: datetime) -> tuple[list[Move], datetime]:
        """Every large move from `since` on, and the time they are complete to; starts the collection."""
        if not self._up.settings.hafah_url:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{APP} is not configured")
        self.start()
        if self._as_of and self._since and self._since <= since:
            return self._moves, self._as_of
        if self._error:
            raise self._error
        raise HafAiError(ErrorCode.BUSY, "still collecting the stake moves of these days", retry_after_s=60)
