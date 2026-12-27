"""Citation links and the citation resolver's click counts (plan §4, §6; proposal #391 promises
500 citation click-throughs a week).

With HAF_AI_RESOLVER_URL set, the `link` and `citation` of every post a tool returns, other than
the replies in a thread, point at HAF AI's own route
`<resolver>/go/@author/permlink?c=<client>&s=<signature>`. That route counts the click and
redirects (302) to the post on HAF_AI_FRONTEND_URL. Replies keep direct front-end links, so a
thread's response budget holds as many replies as before. Unset, every link goes straight to the
front end, as before; the route still redirects (links already handed out keep working) but
counts nothing.

No open redirect: the route accepts only an account name and a permlink of the shapes HAF AI
itself returns (ids.py), and the destination's scheme, host and path prefix come only from
HAF_AI_FRONTEND_URL. Nothing from the query string reaches the destination.

Only links HAF AI handed out count: `s` is an HMAC of the post and the client tag under a key
kept in HAF_AI_DATA_DIR (resolver.key), so a made-up post or a changed tag redirects but is not
counted. Links signed under another key (a lost key, or no data directory across a restart) stop
counting too.

What HAF AI stores: per UTC day, client tag and kind (`reader` or `automated`), a count. No
address, no post, no user agent. `c` is one of CLIENT_TAGS, mapped from the User-Agent of the
tool call that produced the link, so clicks can be set against calls per client (plan §6). The
node's web server access log, when on, records these requests like any other route.

A click counts as a `reader` when it looks like a person opening the link in a browser: a GET
whose Sec-Fetch-Mode is `navigate` and Sec-Fetch-Dest `document` (what browsers send for a
followed link, never for a fetch), from a browser User-Agent that is not on the automated list,
and not a prefetch. Everything else that GETs the link is counted as `automated` (link previews,
agents fetching the page, crawlers, scripts); HEAD requests are not counted. A reader is the
rate-limit bucket, widened to its /48 for IPv6 (as the search breaker counts clients): one reader
counts once per post per UTC day, and each reader at most READER_DAY_MAX reader and
AUTOMATED_DAY_MAX automated clicks a day. That memory is kept in this process only (as digests
under a per-process key, never addresses) and is gone on restart.

Next to the clicks, each day stores `reader_days` per client: how many distinct readers clicked
that day. Clicks far above reader-days mean a few addresses clicking a lot.

What still gets past: anything sending those headers (they are the caller's to choose, so a
script can pose as a browser) on links HAF AI really returned, up to the daily cap per address;
someone with many addresses multiplies that, which reader_days then shows as one reader each.
What is missed: links copied as text, browsers or extensions that strip the Sec-Fetch headers,
and some in-app browsers whose User-Agent names their app (Telegram, WhatsApp, Baidu) or
contains "bot" (some phone models).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .controls import quorum_key
from .ids import is_post_id

log = logging.getLogger("haf_ai.citations")

# The client tags a link may carry: (a lowercase User-Agent fragment, its tag), first match wins.
# The list is fixed, so a tag never carries anything a caller chose. claude.ai's connector sends
# `Claude-User` (testapi's access log, 2026-12-23 to 26: every connector call).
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
# The stored kind counting distinct readers per day and client (summed over a week: reader-days).
READER_DAYS = "reader_days"
DB_NAME = "clicks.sqlite3"
KEY_NAME = "resolver.key"
# 9 bytes of HMAC-SHA256, base64url: 12 characters.
SIGNATURE_BYTES = 9
SIGNATURE_RE = re.compile(r"\A[A-Za-z0-9_-]{12}\Z")
# Clicks one reader may have counted a day. A person rarely opens more than a few citations a
# day; a low cap keeps one address from adding much. The caps also bound the day's memory per
# reader, so a flood of addresses fills it slowly.
READER_DAY_MAX = 5
AUTOMATED_DAY_MAX = 20
# Distinct (reader, post, kind) a day kept for counting each once. Past it a click is not
# counted, and no new reader is remembered (logged once a day): an undercount, never an inflated
# total. With the caps above, one reader holds at most 25 entries.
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


def signature(key: bytes, author: str, permlink: str, client: str) -> str:
    mac = hmac.new(key, f"{author}/{permlink}\0{client}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac[:SIGNATURE_BYTES]).decode()


@dataclass(frozen=True)
class Links:
    """How one response's links are made. `resolver_url` empty: direct front-end links."""

    frontend_url: str
    resolver_url: str = ""
    client: str = OTHER
    key: bytes = field(default=b"", repr=False)

    def direct(self, author: str, permlink: str) -> str:
        return f"{self.frontend_url}/@{author}/{quote(permlink, safe='')}"

    def account(self, name: str) -> str:
        return f"{self.frontend_url}/@{name}"

    def community(self, name: str) -> str:
        return f"{self.frontend_url}/trending/{name}"

    def counted(self, author: str, permlink: str) -> str:
        """The link a post is cited with: through the resolver when it is on."""
        if not self.resolver_url:
            return self.direct(author, permlink)
        s = signature(self.key, author, permlink, self.client)
        return f"{self.resolver_url}/go/@{author}/{quote(permlink, safe='')}?c={self.client}&s={s}"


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


def load_key(data_dir: str, name: str = KEY_NAME) -> bytes:
    """A key (the link-signing one by default): read from (or created in) data_dir, readable by
    the service alone. Without a usable directory a key for this process only (logged): links
    stop counting on restart."""
    if data_dir:
        try:
            return _kept_key(Path(data_dir) / name)
        except OSError:
            log.exception("cannot keep %s in %s; it lasts until restart", name, data_dir)
    else:
        log.warning("HAF_AI_DATA_DIR is unset: %s and the counts last until restart", name)
    return secrets.token_bytes(32)


def _read_key(path: Path) -> bytes | None:
    """The file's bytes; None when there is no file (or only a dangling link)."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_new(path: Path, key: bytes) -> None:
    """Creates `path` (never an existing file), readable by the service alone, and syncs it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(key)
        out.flush()
        os.fsync(out.fileno())


def _kept_key(path: Path) -> bytes:
    """The key in `path`, placed there whole if there is none: written to a temporary file first,
    so a crash never leaves a short key, and of two processes starting at once the first to place
    its key wins (the other reads it)."""
    for _ in range(3):
        old = _read_key(path)
        if old is not None and len(old) >= 32:
            return old
        if old is not None:
            # Never a working key (a write cut short): nothing was signed with it.
            log.warning("%s holds %d bytes, not a key; making a new one", path, len(old))
        key = secrets.token_bytes(32)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
        try:
            _write_new(tmp, key)
            if old is not None:
                if len(_read_key(path) or b"") >= 32:
                    continue  # another process replaced the short file meanwhile: read its key
                os.replace(tmp, path)
                return key
            try:
                os.link(tmp, path)
            except FileExistsError:
                continue  # another process placed its key first (or a dangling link is there)
            except OSError:  # no hard links on this filesystem: create the file in place
                try:
                    _write_new(path, key)
                except FileExistsError:
                    continue
            return key
        finally:
            tmp.unlink(missing_ok=True)
    raise OSError(f"{path} keeps changing or cannot be read as a key")


class ClickStore:
    """Daily counts in SQLite: a file under HAF_AI_DATA_DIR, or memory when it is unset."""

    def __init__(self, data_dir: str, *, read_only: bool = False) -> None:
        self.path = str(Path(data_dir) / DB_NAME) if data_dir else ":memory:"
        self._lock = threading.Lock()
        if read_only:
            self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            return
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            if data_dir:
                # WAL with NORMAL: a commit no longer waits for the disk; a power cut can lose the
                # last moments of counts, never corrupt the file.
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS clicks (day TEXT NOT NULL, client TEXT NOT NULL,"
                " kind TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY (day, client, kind))"
                " WITHOUT ROWID"
            )
        except sqlite3.Error:
            self._db.close()
            raise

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
        return ClickStore("")
    try:
        return ClickStore(data_dir)
    except (sqlite3.Error, OSError):
        log.exception("cannot open the click store in %s; counting in memory only", data_dir)
        return ClickStore("")


class ClickCounter:
    """Counts each (reader, post, kind) once per UTC day within the daily caps, then has the click
    written by its own single thread: the redirect does not wait for the write, and a flood of
    writes cannot hold up the default pool (DNS lookups, other worker jobs)."""

    def __init__(self, store: ClickStore, clock: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self._clock = clock or (lambda: datetime.now(UTC))
        # A key known to this process only: the day's set holds digests, never addresses.
        self._key = secrets.token_bytes(16)
        self._day: date | None = None
        self._seen: set[bytes] = set()
        self._per_reader: dict[bytes, dict[str, int]] = {}
        self._reader_clients: set[bytes] = set()
        self._warned_full = False
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="haf-ai-clicks")

    def admit(self, bucket: str, author: str, permlink: str, kind: str) -> date | None:
        """The day to count the click on, or None when it is not counted: this reader opened this
        post today already, reached the day's cap, or the day's memory is full. On the event loop
        only."""
        day = self._clock().date()
        if day != self._day:
            self._day, self._seen, self._per_reader, self._reader_clients = day, set(), {}, set()
            self._warned_full = False
        reader = self._digest(quorum_key(bucket))
        counts = self._per_reader.get(reader)
        if counts is not None and counts[kind] >= (READER_DAY_MAX if kind == READER else AUTOMATED_DAY_MAX):
            return None
        digest = self._digest(f"{reader.hex()}\0{author}/{permlink}\0{kind}")
        if digest in self._seen:
            return None
        if len(self._seen) >= DEDUPE_MAX:
            if not self._warned_full:
                log.warning("%d distinct clicks today; further clicks are not counted until tomorrow", DEDUPE_MAX)
                self._warned_full = True
            return None
        self._seen.add(digest)
        if counts is None:
            counts = self._per_reader[reader] = {READER: 0, AUTOMATED: 0}
        counts[kind] += 1
        return day

    def _digest(self, text: str) -> bytes:
        return hashlib.blake2b(text.encode(), key=self._key, digest_size=12).digest()

    def record(self, bucket: str, author: str, permlink: str, client: str, kind: str) -> bool:
        """True when the click is counted; the write is queued, and a failed one logged."""
        day = self.admit(bucket, author, permlink, kind)
        if day is None:
            return False
        client = client if client in TAGS else OTHER
        self._writer.submit(self._write, day, client, kind)
        if kind == READER:
            # The reader's first counted click today for this client: one more reader-day.
            first = self._digest(f"{quorum_key(bucket)}\0{client}")
            if first not in self._reader_clients:
                self._reader_clients.add(first)
                self._writer.submit(self._write, day, client, READER_DAYS)
        return True

    def _write(self, day: date, client: str, kind: str) -> None:
        try:
            self.store.add(day, client, kind)
        except sqlite3.Error:
            log.exception("could not store a click")

    def flush(self) -> None:
        """Wait for the queued writes (tests, shutdown)."""
        self._writer.submit(lambda: None).result()


class Resolver:
    """The resolver's settings, signing key and (opened on the first click) its counter."""

    def __init__(self, frontend_url: str, resolver_url: str, data_dir: str) -> None:
        self.frontend_url, self.url, self._data_dir = frontend_url, resolver_url, data_dir
        self.key = load_key(data_dir) if resolver_url else b""
        self._counter: ClickCounter | None = None

    def links(self, client: str) -> Links:
        return Links(self.frontend_url, self.url, client, self.key)

    def signed(self, author: str, permlink: str, client: str, sig: str) -> bool:
        """Whether `sig` is this server's signature of the link: only such clicks are counted."""
        if not self.url or client not in TAGS or not SIGNATURE_RE.match(sig):
            return False
        return hmac.compare_digest(sig, signature(self.key, author, permlink, client))

    @property
    def counter(self) -> ClickCounter:
        if self._counter is None:
            self._counter = ClickCounter(open_store(self._data_dir))
        return self._counter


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
    """`haf-ai-clicks [--weeks N]`: weekly click totals as JSON, read (read-only) from
    HAF_AI_DATA_DIR (in the node's stack: `docker compose exec haf-ai haf-ai-clicks`)."""
    parser = argparse.ArgumentParser(prog="haf-ai-clicks")
    parser.add_argument("--weeks", type=int, default=13, help="weeks to show, this one included")
    args = parser.parse_args(argv)
    data_dir = os.environ.get("HAF_AI_DATA_DIR", "").strip()
    if not data_dir:
        raise SystemExit("no click store: HAF_AI_DATA_DIR is unset (clicks are counted in memory only)")
    if not (Path(data_dir) / DB_NAME).exists():
        raise SystemExit(
            f"no click store in {data_dir}: no click counted yet, or the directory is not writable"
            " (then clicks are counted in memory only: see the server's log)"
        )
    store = ClickStore(data_dir, read_only=True)
    since = _week_start(datetime.now(UTC).date()) - timedelta(weeks=max(1, args.weeks) - 1)
    print(json.dumps(weekly(store.rows(since)), indent=2))
    store.close()


if __name__ == "__main__":
    main()
