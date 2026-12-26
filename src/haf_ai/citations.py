"""Citation links and the citation resolver's click counts (plan §4, §6; proposal #391 promises
500 citation click-throughs a week).

With HAF_AI_RESOLVER_URL set, the `link` and `citation` of every post a tool returns, other than
the replies in a thread, point at HAF AI's own route `<resolver>/go/@author/permlink?c=<client>`.
That route counts the click and redirects (302) to the post on HAF_AI_FRONTEND_URL. Replies keep
direct front-end links, so a thread's response budget holds as many replies as before. Unset,
every link goes straight to the front end, as before; the route still redirects (links already
handed out keep working) but counts nothing.

No open redirect: the route accepts only an account name and a permlink of the shapes HAF AI
itself returns (ids.py), and the destination's scheme, host and path prefix come only from
HAF_AI_FRONTEND_URL. Nothing from the query string reaches the destination.

What is stored: per UTC day, client tag and kind (`reader` or `automated`), a count. No address,
no post, no user agent. `c` is one of CLIENT_TAGS, mapped from the User-Agent of the tool call
that produced the link, so clicks can be set against calls per client (plan §6).

A click counts as a `reader` when it looks like a person opening the link in a browser: a GET
whose Sec-Fetch-Mode is `navigate` and Sec-Fetch-Dest `document` (what browsers send for a
followed link, never for a fetch), from a browser User-Agent that is not on the automated list,
and not a prefetch. Everything else that GETs the link is counted as `automated` (link previews,
agents fetching the page, crawlers, scripts); HEAD requests are not counted. The same reader
(the rate-limit bucket: an address, or an IPv6 /64) opening the same post counts once per UTC
day; that memory is kept in this process only and is gone on restart.

What still gets past: a real browser driven by a program (headless Chrome sends the same
headers), a preview service that poses as a browser, and one person clicking from many
addresses. What is missed: links copied as text, and browsers or extensions that strip the
Sec-Fetch headers.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .ids import is_post_id

log = logging.getLogger("haf_ai.citations")

# The client tags a link may carry: (a lowercase User-Agent fragment, its tag), first match wins.
# The list is fixed, so a tag never carries anything a caller chose.
CLIENT_TAGS: tuple[tuple[str, str], ...] = (
    ("claude-user", "claude-ai"),
    ("claude-code", "claude-code"),
    ("cursor", "cursor"),
    ("openai-mcp", "chatgpt"),
    ("chatgpt", "chatgpt"),
    ("haf-ai-ui", "haf-ai-ui"),
    ("visual studio code", "vscode"),
    ("vscode", "vscode"),
)
OTHER = "other"
TAGS = frozenset({tag for _, tag in CLIENT_TAGS} | {OTHER})
# The tag of the tool call being served, set by the HTTP layer (web.py); stdio calls stay OTHER.
CLIENT_TAG: ContextVar[str] = ContextVar("haf_ai_client_tag", default=OTHER)

READER, AUTOMATED = "reader", "automated"
DB_NAME = "clicks.sqlite3"
# Distinct (reader, post, kind) a day kept for counting each once. Past it a click is not
# counted (logged once a day): an undercount, never an inflated total.
DEDUPE_MAX = 200_000
# User agents that announce a program, not a person. Browser user agents start with Mozilla/
# and contain none of these.
_AUTOMATED_UA = re.compile(
    r"bot|crawl|spider|slurp|preview|fetch|scrape|monitor|curl|wget|python|httpx|aiohttp|"
    r"requests|go-http|java|okhttp|node|axios|undici|libwww|perl|ruby|php|headless|phantom|"
    r"puppeteer|playwright|selenium|facebookexternalhit|embedly|whatsapp|telegram|slack|"
    r"discord|skype|vkshare|pinterest|tumblr|bitly|claude|anthropic|openai|chatgpt|gpt|"
    r"perplexity|cohere|bytespider|petal|yandex|baidu|lighthouse",
    re.IGNORECASE,
)


def client_tag(user_agent: str) -> str:
    agent = user_agent.lower()
    for fragment, tag in CLIENT_TAGS:
        if fragment in agent:
            return tag
    return OTHER


@dataclass(frozen=True)
class Links:
    """How one response's links are made. `resolver_url` empty: direct front-end links."""

    frontend_url: str
    resolver_url: str = ""
    client: str = OTHER

    def direct(self, author: str, permlink: str) -> str:
        return f"{self.frontend_url}/@{author}/{quote(permlink, safe='')}"

    def counted(self, author: str, permlink: str) -> str:
        """The link a post is cited with: through the resolver when it is on."""
        if not self.resolver_url:
            return self.direct(author, permlink)
        return f"{self.resolver_url}/go/@{author}/{quote(permlink, safe='')}?c={self.client}"


def as_links(value: Links | str) -> Links:
    return value if isinstance(value, Links) else Links(value)


def citation(author: str, link: str) -> str:
    return f"— @{author} on Hive: {link}"


def destination(frontend_url: str, author: str, permlink: str) -> str | None:
    """Where /go/@author/permlink redirects, or None when the pair is not a post id HAF AI would
    have linked (then the route answers 404 and redirects nowhere)."""
    return Links(frontend_url).direct(author, permlink) if is_post_id(author, permlink) else None


def classify(method: str, headers: Mapping[str, str]) -> str | None:
    """READER, AUTOMATED, or None for a request that is not counted (HEAD)."""
    if method != "GET":
        return None
    purpose = f"{headers.get('sec-purpose', '')} {headers.get('purpose', '')}".lower()
    agent = headers.get("user-agent", "")
    if (
        "prefetch" not in purpose
        and "prerender" not in purpose
        and agent.startswith("Mozilla/")
        and not _AUTOMATED_UA.search(agent)
        and headers.get("sec-fetch-mode", "").lower() == "navigate"
        and headers.get("sec-fetch-dest", "").lower() == "document"
    ):
        return READER
    return AUTOMATED


class ClickStore:
    """Daily counts in SQLite: a file under HAF_AI_DATA_DIR, or memory when it is unset. Writes
    are one UPSERT per counted click (a few hundred a day are expected), so a crash loses none."""

    def __init__(self, data_dir: str) -> None:
        self.path = str(Path(data_dir) / DB_NAME) if data_dir else ":memory:"
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        if data_dir:
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS clicks (day TEXT NOT NULL, client TEXT NOT NULL,"
            " kind TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY (day, client, kind))"
            " WITHOUT ROWID"
        )

    def add(self, day: date, client: str, kind: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO clicks VALUES (?, ?, ?, 1)"
                " ON CONFLICT (day, client, kind) DO UPDATE SET count = count + 1",
                (day.isoformat(), client, kind),
            )

    def rows(self, since: date) -> list[tuple[str, str, str, int]]:
        with self._lock:
            return self._db.execute(
                "SELECT day, client, kind, count FROM clicks WHERE day >= ? ORDER BY day",
                (since.isoformat(),),
            ).fetchall()

    def close(self) -> None:
        with self._lock:
            self._db.close()


def open_store(data_dir: str) -> ClickStore:
    """The click store, falling back to memory (logged) when the directory cannot hold it: the
    resolver keeps redirecting either way."""
    if not data_dir:
        log.warning("HAF_AI_DATA_DIR is unset: click counts are kept in memory and lost on restart")
        return ClickStore("")
    try:
        return ClickStore(data_dir)
    except (sqlite3.Error, OSError):
        log.exception("cannot open the click store in %s; counting in memory only", data_dir)
        return ClickStore("")


class ClickCounter:
    """Counts each (reader, post, kind) once per UTC day, then stores the click."""

    def __init__(self, store: ClickStore, clock: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self._clock = clock or (lambda: datetime.now(UTC))
        # A key known to this process only: the day's set holds digests, never addresses.
        self._key = secrets.token_bytes(16)
        self._day: date | None = None
        self._seen: set[bytes] = set()
        self._warned_full = False

    def _today(self) -> date:
        return self._clock().date()

    def admit(self, reader: str, author: str, permlink: str, kind: str) -> date | None:
        """The day to count the click on, or None when it is not counted: this reader opened
        this post today already, or the day's memory is full. On the event loop only."""
        day = self._today()
        if day != self._day:
            self._day, self._seen, self._warned_full = day, set(), False
        digest = hashlib.blake2b(
            f"{reader}\0{author}/{permlink}\0{kind}".encode(), key=self._key, digest_size=12
        ).digest()
        if digest in self._seen:
            return None
        if len(self._seen) >= DEDUPE_MAX:
            if not self._warned_full:
                log.warning("%d distinct clicks today; further clicks are not counted until tomorrow", DEDUPE_MAX)
                self._warned_full = True
            return None
        self._seen.add(digest)
        return day

    async def record(self, reader: str, author: str, permlink: str, client: str, kind: str) -> bool:
        """True when the click was counted and stored. The write runs on a worker thread (a
        commit waits for the disk); a failed one is logged, since the redirect must not fail."""
        day = self.admit(reader, author, permlink, kind)
        if day is None:
            return False
        try:
            await asyncio.to_thread(self.store.add, day, client if client in TAGS else OTHER, kind)
        except sqlite3.Error:
            log.exception("could not store a click")
            return False
        return True


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def weekly(rows: Iterable[tuple[str, str, str, int]]) -> list[dict[str, Any]]:
    """Daily rows to ISO weeks (Monday to Sunday, UTC), oldest first."""
    totals: dict[date, dict[str, int]] = {}
    clients: dict[date, dict[str, dict[str, int]]] = {}
    for day_text, client, kind, count in rows:
        start = _week_start(date.fromisoformat(day_text))
        total = totals.setdefault(start, {READER: 0, AUTOMATED: 0})
        total[kind] = total.get(kind, 0) + count
        entry = clients.setdefault(start, {}).setdefault(client, {READER: 0, AUTOMATED: 0})
        entry[kind] = entry.get(kind, 0) + count
    return [
        {
            "week": f"{start.isocalendar().year}-W{start.isocalendar().week:02d}",
            "from": start.isoformat(),
            "to": (start + timedelta(days=6)).isoformat(),
            **totals[start],
            "by_client": clients[start],
        }
        for start in sorted(totals)
    ]


def main(argv: list[str] | None = None) -> None:
    """`haf-ai-clicks [--weeks N]`: weekly click totals as JSON, read from HAF_AI_DATA_DIR
    (in the node's stack: `docker compose exec haf-ai haf-ai-clicks`)."""
    parser = argparse.ArgumentParser(prog="haf-ai-clicks")
    parser.add_argument("--weeks", type=int, default=13, help="weeks to show, this one included")
    args = parser.parse_args(argv)
    data_dir = os.environ.get("HAF_AI_DATA_DIR", "").strip()
    if not data_dir or not (Path(data_dir) / DB_NAME).exists():
        raise SystemExit("no click store: HAF_AI_DATA_DIR is unset or holds no clicks yet")
    store = ClickStore(data_dir)
    since = _week_start(datetime.now(UTC).date()) - timedelta(weeks=max(1, args.weeks) - 1)
    print(json.dumps(weekly(store.rows(since)), indent=2))
    store.close()


if __name__ == "__main__":
    main()
