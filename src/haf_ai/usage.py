"""Usage metrics (opt-in: HAF_AI_METRICS=on, with HAF_AI_DATA_DIR): how much HAF AI is used, by
which clients, how the calls go, and how many callers and readers come back.

What is stored, in HAF_AI_DATA_DIR/usage.sqlite3:

- `calls`: per UTC day, tool, outcome and client tag (citations.CLIENT_TAGS), a count; kept
  CALL_DAYS days. The outcome is `ok`, the tool's `error.code` (busy, rate_limited, ...),
  `error` for another failed result, `protocol_error` for a JSON-RPC error, `http_<status>` for
  a refused request.
- `actors`: one row per caller (the address a tool call came from: an IPv4 address or an IPv6
  /64, the rate limit's bucket) or reader (an address that followed a counted citation link as a
  person, citations.READER), per client tag. The address is kept only as an HMAC under a key in
  HAF_AI_DATA_DIR (usage.key), with the ISO week it was last seen and which of the
  MASK_WEEKS weeks before that it was seen in. A row goes ACTOR_WEEKS weeks after it was last
  seen. With the key, the 2^32 IPv4 addresses can be tried against a row: the rows are
  pseudonymous, not anonymous, and the key never leaves the volume.

Nothing else: no query, post, account name, address or user agent.

claude.ai (User-Agent `Claude-User`) calls its connectors from a few Anthropic addresses for all
its users, so it counts as ONE caller, reported with its call volume; the readers who follow its
citation links stand in for its users. Requests whose User-Agent contains one of
HAF_AI_METRICS_IGNORE_UA (our own probes) are not counted.

Read with `haf-ai-usage [--weeks N]` (in the node's stack: `docker compose exec haf-ai
haf-ai-usage`): JSON per ISO week, never served over HTTP.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .citations import load_key
from .controls import quorum_key
from .errors import ErrorCode

log = logging.getLogger(__name__)

DB_NAME = "usage.sqlite3"
KEY_NAME = "usage.key"
CALLER, READER = "caller", "reader"
# The attribute of the MCP server object that carries its Usage (None: metrics off) to web.http_app.
USAGE_ATTR = "haf_ai_usage"
CLAUDE_AI = "claude-ai"
CALL_DAYS = 400
ACTOR_WEEKS = 13  # a row goes this many weeks after it was last seen
MASK_WEEKS = 26  # weeks of activity kept per row: enough to tell "returning" for ACTOR_WEEKS weeks
RETURN_WEEKS = 12  # returning = seen in one of the 12 weeks before
# Distinct actors remembered per week; past it new ones are not recorded (warned once), so a flood
# of addresses cannot grow the table without bound.
WEEK_ACTORS_MAX = 200_000
OUTCOMES = frozenset(str(code) for code in ErrorCode)
# Outcomes of a call a tool actually ran: only these mark a caller active and count in `calls`.
# Refusals (rate_limited from the middleware, unknown tools, protocol errors, http_<status>) are
# counted apart as `refused`, so a flood of refused requests adds neither calls nor callers.
SERVED = frozenset({"ok", "cancelled"} | (OUTCOMES - {"rate_limited"}))
# Writes queued for the writer thread at most; past it a record is dropped (counted, warned once),
# so a stalled volume cannot grow memory without bound.
MAX_PENDING = 10_000
# The tools a call is counted under (server.py's; a test keeps the two in step); any other name
# counts as "unknown", so made-up names cannot add rows.
TOOLS = frozenset(
    {
        "communities",
        "expired_votes",
        "get_account",
        "get_account_posts",
        "get_discussion",
        "get_posts",
        "get_ranked_posts",
        "network_stats",
        "node_status",
        "proposals",
        "resolve_url",
        "search_posts",
        "similar_posts",
        "stake_moves",
        "witnesses",
    }
)
_EPOCH_MONDAY = date(1970, 1, 5)


def week_index(day: date) -> int:
    """Weeks since 1970-01-05, Monday to Sunday (ISO weeks)."""
    return (day - _EPOCH_MONDAY).days // 7


def week_monday(index: int) -> date:
    return _EPOCH_MONDAY + timedelta(weeks=index)


def outcome(status: int, body: bytes) -> str:
    """How a tools/call went, from the HTTP status and the JSON-RPC reply."""
    if status != 200:
        return f"http_{status}"
    try:
        message = json.loads(body)
    except ValueError:
        return "protocol_error"
    if not isinstance(message, dict) or "error" in message or not isinstance(message.get("result"), dict):
        return "protocol_error"
    result = message["result"]
    if not result.get("isError"):
        return "ok"
    error = (result.get("structuredContent") or {}).get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if code in OUTCOMES else "error"


class UsageStore:
    """The two tables in SQLite: a file under data_dir, or memory when it is empty."""

    def __init__(self, data_dir: str, *, read_only: bool = False) -> None:
        self.path = str(Path(data_dir) / DB_NAME) if data_dir else ":memory:"
        self._lock = threading.Lock()
        if read_only:
            self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            return
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            if data_dir:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS calls (day TEXT NOT NULL, tool TEXT NOT NULL, outcome TEXT NOT NULL,"
                " client TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY (day, tool, outcome, client))"
                " WITHOUT ROWID"
            )
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS actors (id BLOB NOT NULL, role TEXT NOT NULL, client TEXT NOT NULL,"
                " last_week INTEGER NOT NULL, mask INTEGER NOT NULL, PRIMARY KEY (id, role, client))"
                " WITHOUT ROWID"
            )
        except sqlite3.Error:
            self._db.close()
            raise

    def add_call(self, day: date, tool: str, result: str, client: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO calls VALUES (?, ?, ?, ?, 1)"
                " ON CONFLICT (day, tool, outcome, client) DO UPDATE SET count = count + 1",
                (day.isoformat(), tool, result, client),
            )

    def seen(self, actor: bytes, role: str, client: str, week: int) -> None:
        """Marks the actor active in `week`: the mask's bit k is the week `last_week - k`."""
        with self._lock:
            self._db.execute(
                "INSERT INTO actors VALUES (?, ?, ?, ?, 1) ON CONFLICT (id, role, client) DO UPDATE SET"
                " mask = CASE WHEN excluded.last_week > last_week"
                "   THEN ((mask << min(excluded.last_week - last_week, 63)) | 1) & ?"
                "   ELSE mask | (1 << min(last_week - excluded.last_week, 63)) & ? END,"
                " last_week = max(last_week, excluded.last_week)",
                (actor, role, client, week, (1 << MASK_WEEKS) - 1, (1 << MASK_WEEKS) - 1),
            )

    def prune(self, today: date) -> None:
        with self._lock:
            self._db.execute("DELETE FROM calls WHERE day < ?", ((today - timedelta(days=CALL_DAYS)).isoformat(),))
            self._db.execute("DELETE FROM actors WHERE last_week < ?", (week_index(today) - ACTOR_WEEKS,))

    def calls(self, since: date) -> list[tuple[str, str, str, str, int]]:
        with self._lock:
            return self._db.execute(
                "SELECT day, tool, outcome, client, count FROM calls WHERE day >= ? ORDER BY day", (since.isoformat(),)
            ).fetchall()

    def actors(self) -> list[tuple[bytes, str, str, int, int]]:
        with self._lock:
            return self._db.execute("SELECT id, role, client, last_week, mask FROM actors").fetchall()

    def close(self) -> None:
        with self._lock:
            self._db.close()


class Usage:
    """Records calls and actors; the writes go to one thread of their own, as the clicks do."""

    def __init__(
        self,
        data_dir: str,
        ignore_agents: tuple[str, ...] = (),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.ignore_agents = tuple(a.lower() for a in ignore_agents if a)
        self._clock = clock or (lambda: datetime.now(UTC))
        self.key = load_key(data_dir, KEY_NAME)
        try:
            self.store = UsageStore(data_dir)
        except (sqlite3.Error, OSError):
            log.exception("cannot open the usage store in %s; counting in memory only", data_dir)
            self.store = UsageStore("")
        self._day: date | None = None
        self._week_seen: set[tuple[bytes, str, str]] = set()
        self._week: int | None = None
        self._warned_full = False
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="haf-ai-usage")
        self._slots = threading.BoundedSemaphore(MAX_PENDING)
        self.dropped = 0
        log.info("usage metrics on (store %s)", self.store.path)

    def ignored(self, agent: str) -> bool:
        agent = agent.lower()
        return any(a in agent for a in self.ignore_agents)

    def call(self, bucket: str | None, client: str, tool: str, result: str) -> None:
        """One tools/call: counted, and, when a tool ran it (SERVED), its caller marked active this
        week. On the event loop. `client` is a citations.CLIENT_TAGS tag (citations.client_tag)."""
        tool = tool if tool in TOOLS else "unknown"
        day = self._today()
        self._submit(self.store.add_call, day, tool, result, client)
        if tool == "unknown" or result not in SERVED:
            return
        if client == CLAUDE_AI:
            self._actor(CLAUDE_AI.encode(), CALLER, client, day)
        elif bucket is not None:
            self._actor(self._pseudonym(bucket), CALLER, client, day)

    def reader(self, bucket: str, client: str) -> None:
        """A counted reader click on a link handed out to `client` (a tag its signature covers)."""
        self._actor(self._pseudonym(bucket), READER, client, self._today())

    def _submit(self, write: Callable[..., None], *args: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.dropped += 1
            if self.dropped == 1:
                log.warning("usage writes are %d behind; dropping records until the store catches up", MAX_PENDING)
            return
        self._writer.submit(self._write, write, *args)

    def flush(self) -> None:
        """Wait for the queued writes (tests, shutdown)."""
        self._writer.submit(lambda: None).result()

    def _pseudonym(self, bucket: str) -> bytes:
        # IPv6 per /48 (as the breaker and the click caps count): one network's many /64s are one.
        return hmac.new(self.key, quorum_key(bucket).encode(), hashlib.sha256).digest()[:16]

    def _today(self) -> date:
        day = self._clock().date()
        if day != self._day:
            self._day = day
            self._submit(self.store.prune, day)
        return day

    def _actor(self, actor: bytes, role: str, client: str, day: date) -> None:
        week = week_index(day)
        if week != self._week:
            self._week, self._week_seen, self._warned_full = week, set(), False
        entry = (actor, role, client)
        if entry in self._week_seen:
            return
        if len(self._week_seen) >= WEEK_ACTORS_MAX:
            if not self._warned_full:
                log.warning(
                    "%d distinct callers and readers this week in this process; new ones are not recorded",
                    WEEK_ACTORS_MAX,
                )
                self._warned_full = True
            return
        self._week_seen.add(entry)
        self._submit(self.store.seen, actor, role, client, week)

    def _write(self, write: Callable[..., None], *args: Any) -> None:
        try:
            write(*args)
        except sqlite3.Error:
            log.exception("could not store a usage record")
        finally:
            self._slots.release()


def prune_kept(data_dir: str, today: date | None = None) -> None:
    """With metrics off, still drop rows past their retention from a store left on the volume
    (at startup), so turning metrics off never keeps pseudonymous rows longer than promised."""
    if not data_dir or not (Path(data_dir) / DB_NAME).exists():
        return
    try:
        store = UsageStore(data_dir)
        store.prune(today or datetime.now(UTC).date())
        store.close()
    except (sqlite3.Error, OSError):
        log.exception("could not prune the usage store in %s", data_dir)


def _active(last_week: int, mask: int, week: int) -> bool:
    offset = last_week - week
    return 0 <= offset < MASK_WEEKS and bool(mask >> offset & 1)


def _returning(last_week: int, mask: int, week: int) -> bool:
    return any(_active(last_week, mask, week - k) for k in range(1, RETURN_WEEKS + 1))


def report(store: UsageStore, weeks: int, today: date) -> list[dict[str, Any]]:
    """The last `weeks` ISO weeks (at most ACTOR_WEEKS), oldest first."""
    weeks = max(1, min(weeks, ACTOR_WEEKS))
    current = week_index(today)
    first = current - weeks + 1
    out: dict[int, dict[str, Any]] = {}
    for w in range(first, current + 1):
        monday = week_monday(w)
        out[w] = {
            "week": f"{monday.isocalendar().year}-W{monday.isocalendar().week:02d}",
            "from": monday.isoformat(),
            "to": (monday + timedelta(days=6)).isoformat(),
            "calls": 0,
            "refused": 0,
            "calls_by_client": {},
            "calls_by_tool": {},
            "callers": {"distinct": 0, "returning": 0, "by_client": {}},
            "readers": {"distinct": 0, "returning": 0, "by_client": {}},
        }
    for day_text, tool, result, client, count in store.calls(week_monday(first)):
        entry = out.get(week_index(date.fromisoformat(day_text)))
        if entry is None:
            continue  # dated after today (the clock was set back)
        served = tool != "unknown" and result in SERVED
        entry["calls" if served else "refused"] += count
        if served:
            entry["calls_by_client"][client] = entry["calls_by_client"].get(client, 0) + count
        by_outcome = entry["calls_by_tool"].setdefault(tool, {})
        by_outcome[result] = by_outcome.get(result, 0) + count
    # An actor's rows, one per client: distinct and returning overall look at all of them (one
    # address using two clients is one caller, returning if seen under either before).
    rows: dict[tuple[str, bytes], list[tuple[str, int, int]]] = {}
    for actor, role, client, last_week, mask in store.actors():
        if role in (CALLER, READER):
            rows.setdefault((role, actor), []).append((client, last_week, mask))
    for (role, _actor), history in rows.items():
        for w, entry in out.items():
            active = [(c, lw, m) for c, lw, m in history if _active(lw, m, w)]
            if not active:
                continue
            totals = entry[role + "s"]
            totals["distinct"] += 1
            totals["returning"] += any(_returning(lw, m, w) for _c, lw, m in history)
            for client, lw, m in active:
                counts = totals["by_client"].setdefault(client, {"distinct": 0, "returning": 0})
                counts["distinct"] += 1
                counts["returning"] += _returning(lw, m, w)
    return [out[w] for w in sorted(out)]


def main(argv: list[str] | None = None) -> None:
    """`haf-ai-usage [--weeks N]`: the weekly usage report as JSON, read (read-only) from
    HAF_AI_DATA_DIR."""
    parser = argparse.ArgumentParser(prog="haf-ai-usage")
    parser.add_argument("--weeks", type=int, default=ACTOR_WEEKS, help=f"weeks to show (at most {ACTOR_WEEKS})")
    args = parser.parse_args(argv)
    data_dir = os.environ.get("HAF_AI_DATA_DIR", "").strip()
    if not data_dir:
        raise SystemExit("no usage store: HAF_AI_DATA_DIR is unset (usage is then kept in memory only)")
    if not (Path(data_dir) / DB_NAME).exists():
        raise SystemExit(
            f"no usage store in {data_dir}: usage metrics were never on, or the directory is not writable"
            " (then usage is kept in memory only: see the server's log)"
        )
    store = UsageStore(data_dir, read_only=True)
    print(json.dumps(report(store, args.weeks, datetime.now(UTC).date()), indent=2))
    store.close()


if __name__ == "__main__":
    main()
