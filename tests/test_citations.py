"""The citation resolver: resolver links in tool results, the /go redirect, click counting."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from haf_ai import citations
from haf_ai.citations import (
    AUTOMATED,
    KEY_NAME,
    READER,
    READER_DAYS,
    ClickCounter,
    ClickStore,
    Links,
    Resolver,
    classify,
    client_tag,
    destination,
    load_key,
    open_store,
    signature,
    weekly,
)
from haf_ai.config import _resolver_url
from haf_ai.errors import HafAiError
from haf_ai.urls import parse_post_url

from .conftest import ROOT, FakeNode
from .test_web import HEADERS, make_client

RESOLVER = "https://node.example/haf-ai-api"
CHROME = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
READER_HEADERS = {
    "User-Agent": CHROME, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1",
}
GO = f"/go/@{ROOT[0]}/{ROOT[1]}"


@pytest.fixture(autouse=True)
def counters(monkeypatch) -> list[ClickCounter]:
    """Every ClickCounter made during a test, so its queued writes can be awaited."""
    made: list[ClickCounter] = []
    original = ClickCounter.__init__

    def init(self: ClickCounter, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(ClickCounter, "__init__", init)
    return made


def signed(data_dir: Any, author: str = ROOT[0], permlink: str = ROOT[1], client: str = "claude-ai") -> str:
    """A /go path signed as the server under test signs it (its key is in data_dir)."""
    key = (data_dir / KEY_NAME).read_bytes()
    return f"/go/@{author}/{permlink}?c={client}&s={signature(key, author, permlink, client)}"


def counts(data_dir: Any, made: list[ClickCounter]) -> dict[tuple[str, str], int]:
    for counter in made:
        counter.flush()
    if not (data_dir / citations.DB_NAME).exists():
        return {}
    store = ClickStore(str(data_dir))
    try:
        return {(client, kind): n for _, client, kind, n in store.rows(date(2000, 1, 1))}
    finally:
        store.close()


def tool(client: Any, name: str, arguments: dict[str, Any], agent: str = "") -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    headers = {**HEADERS, **({"User-Agent": agent} if agent else {})}
    resp = client.post("/mcp", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


# --- links -------------------------------------------------------------------------------------


def test_links_are_direct_unless_the_resolver_is_on() -> None:
    off = Links("https://hive.blog")
    on = Links("https://hive.blog", RESOLVER, "claude-ai", b"k" * 32)
    assert off.counted("alice", "a-post") == "https://hive.blog/@alice/a-post"
    s = signature(b"k" * 32, "alice", "a-post", "claude-ai")
    assert on.counted("alice", "a-post") == f"{RESOLVER}/go/@alice/a-post?c=claude-ai&s={s}" and len(s) == 12
    assert on.direct("alice", "a-post") == "https://hive.blog/@alice/a-post"


@pytest.mark.parametrize(
    ("agent", "tag"),
    [
        ("Claude-User", "claude-ai"),
        ("claude-code/2.1.358", "claude-code"),
        ("Cursor/1.0", "cursor"),
        ("openai-mcp/1.0.0", "chatgpt"),
        ("haf-ai-ui/0.2 (+https://github.com/hdev-core/haf_ai_ui)", "haf-ai-ui"),
        ("python-httpx/0.28", "other"),
        ("", "other"),
    ],
)
def test_client_tags_come_from_a_fixed_list(agent: str, tag: str) -> None:
    assert client_tag(agent) == tag


def _is_signed_link(link: str, tag: str, key: bytes, author: str, permlink: str) -> bool:
    return link == f"{RESOLVER}/go/@{author}/{permlink}?c={tag}&s={signature(key, author, permlink, tag)}"


def test_every_tool_links_posts_through_the_resolver_but_replies_stay_direct(tmp_path) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        args = {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 3}
        thread = tool(client, "get_discussion", args, "Claude-User")
        reply = thread["replies"][0]
        reply_url = f"https://hive.blog/@{ROOT[0]}/{ROOT[1]}#@{reply['author']}/{reply['permlink']}"
        opened = tool(client, "resolve_url", {"url": reply_url, "max_replies": 1}, "Claude-User")
        posts = tool(client, "get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]}, "Cursor/1.0")
        plain = tool(client, "get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]})
        lists = [
            tool(client, "search_posts", {"query": "hive", "limit": 10}, "Claude-User")["posts"],
            tool(client, "get_ranked_posts", {"sort": "trending", "limit": 20}, "Claude-User")["posts"],
            tool(client, "similar_posts", {"author": ROOT[0], "permlink": ROOT[1]}, "Claude-User")["posts"],
        ]
    key = (tmp_path / KEY_NAME).read_bytes()
    assert _is_signed_link(thread["post"]["link"], "claude-ai", key, *ROOT)
    assert thread["post"]["citation"] == f"— @{ROOT[0]} on Hive: {thread['post']['link']}"
    for r in thread["replies"]:
        assert r["link"] == f"https://hive.blog/@{r['author']}/{r['permlink']}" and "/go/" not in r["citation"]
    assert _is_signed_link(opened["thread_post"]["link"], "claude-ai", key, *ROOT)
    # get_posts builds its snippets on a worker thread: the tag must still reach them.
    assert _is_signed_link(posts["posts"][0]["link"], "cursor", key, *ROOT)
    assert _is_signed_link(plain["posts"][0]["link"], "other", key, *ROOT)
    for found in lists:
        assert found, "the fixtures return posts"
        for post in found:
            assert _is_signed_link(post["link"], "claude-ai", key, post["author"], post["permlink"])


def test_resolve_url_opens_its_own_resolver_links(tmp_path) -> None:
    link = f"{RESOLVER}/go/@{ROOT[0]}/{ROOT[1]}?c=claude-ai&s=AAAAAAAAAAAA"
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        out = tool(client, "resolve_url", {"url": link, "max_replies": 1})
    assert (out["post"]["author"], out["post"]["permlink"]) == ROOT


def test_parse_post_url_accepts_only_its_own_resolver() -> None:
    assert parse_post_url(f"{RESOLVER}/go/@alice/a-post?c=x", RESOLVER) == (("alice", "a-post"), None)
    assert parse_post_url("https://node.example/haf-ai-api/go/@alice/a-post/", RESOLVER)[0] == ("alice", "a-post")
    for url in (
        f"{RESOLVER}/go/@alice/a-post",  # without the resolver configured
        "https://other.example/haf-ai-api/go/@alice/a-post",
    ):
        with pytest.raises(HafAiError):
            parse_post_url(url, "" if url.startswith(RESOLVER) else RESOLVER)
    with pytest.raises(HafAiError, match="/go/@author/permlink"):
        parse_post_url(f"{RESOLVER}/go/@Al!ce/a-post", RESOLVER)
    # Its other paths are not post links either.
    with pytest.raises(HafAiError):
        parse_post_url(f"{RESOLVER}/mcp", RESOLVER)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("", True),
        ("off", True),
        ("https://node.example/haf-ai-api/", True),
        ("http://localhost:8000", True),
        ("node.example/haf-ai-api", False),
        ("javascript:alert(1)", False),
        ("https://node.example/x?y=1", False),
        ("https://node.example/x#y", False),
    ],
)
def test_the_resolver_url_must_be_plain_http(value: str, ok: bool) -> None:
    if ok:
        assert _resolver_url(value) in ("", value.rstrip("/"))
    else:
        with pytest.raises(ValueError):
            _resolver_url(value)


# --- the redirect ------------------------------------------------------------------------------


def test_go_redirects_to_the_configured_front_end_only(tmp_path) -> None:
    overrides = dict(resolver_url=RESOLVER, data_dir=str(tmp_path), frontend_url="https://front.example")
    with make_client(FakeNode(), **overrides) as client:
        resp = client.get(f"{signed(tmp_path)}&next=https://evil.example", follow_redirects=False)
        head = client.head(GO, follow_redirects=False)
        slash = client.get(f"{GO}/", headers={"Host": "evil.example"}, follow_redirects=False)
    assert resp.status_code == 302 and head.status_code == 302
    assert resp.headers["location"] == f"https://front.example/@{ROOT[0]}/{ROOT[1]}"
    assert resp.headers["cache-control"] == "no-store" and resp.headers["x-robots-tag"] == "noindex"
    # A trailing slash is served too, not redirected by Starlette to an address built from Host.
    assert slash.status_code == 302 and slash.headers["location"] == resp.headers["location"]


@pytest.mark.parametrize(
    "path",
    [
        "/go/@Alice/a-post",  # upper case: never a name HAF AI returns
        "/go/@a/a-post",  # too short
        "/go/@alice/..",
        "/go/@alice/.hidden",
        "/go/@alice/a%20post",
        "/go/@alice/a%2Fpost",
        "/go/@alice/a%0Apost",
        "/go/@alice//evil.example",
        "/go/alice/a-post",
        "/go/@alice",
        "/go/@" + "a" * 17 + "/p",
        "/go/@alice/" + "p" * 257,
    ],
)
def test_go_refuses_what_is_not_a_post_id(tmp_path, path: str) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 404 and "location" not in resp.headers


def test_destination_never_takes_a_host_from_its_input() -> None:
    assert destination("https://hive.blog", "evil.com", "p") == "https://hive.blog/@evil.com/p"
    assert destination("https://hive.blog", "alice", "p\n") is None
    assert destination("https://hive.blog", "alice", "") is None


# --- counting ----------------------------------------------------------------------------------


def test_a_reader_counts_once_a_day_per_post(tmp_path, counters) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        for _ in range(3):
            assert client.get(signed(tmp_path), headers=READER_HEADERS, follow_redirects=False).status_code == 302
        client.get(signed(tmp_path, permlink="another-post"), headers=READER_HEADERS, follow_redirects=False)
    assert counts(tmp_path, counters) == {("claude-ai", READER): 2, ("claude-ai", READER_DAYS): 1}


@pytest.mark.parametrize(
    "query",
    [
        "",  # no signature at all
        "?c=claude-ai",
        "?c=claude-ai&s=AAAAAAAAAAAA",  # well-formed, wrong
        "?c=claude-ai&s=" + "A" * 40,
        "FORGED_TAG",  # signed for claude-ai, sent as cursor
        "OTHER_POST",  # another post's signature
    ],
)
def test_only_links_the_server_signed_count(tmp_path, counters, query: str) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        good = signed(tmp_path)
        if query == "FORGED_TAG":
            path = good.replace("c=claude-ai", "c=cursor")
        elif query == "OTHER_POST":
            path = f"/go/@{ROOT[0]}/made-up-post?" + good.split("?", 1)[1]
        else:
            path = GO + query
        assert client.get(path, headers=READER_HEADERS, follow_redirects=False).status_code == 302
    assert counts(tmp_path, counters) == {}


def test_the_key_survives_a_restart(tmp_path, counters) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        link = tool(client, "get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]})["posts"][0]["link"]
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        client.get(link.removeprefix(RESOLVER), headers=READER_HEADERS, follow_redirects=False)
    assert counts(tmp_path, counters) == {("other", READER): 1, ("other", READER_DAYS): 1}
    assert (tmp_path / KEY_NAME).stat().st_size == 32


def test_readers_behind_the_proxy_count_apart(tmp_path, counters) -> None:
    overrides = dict(resolver_url=RESOLVER, data_dir=str(tmp_path), trusted_proxies=("10.0.0.2",))
    with make_client(FakeNode(), peer="10.0.0.2", **overrides) as client:
        for address in ("198.51.100.1", "198.51.100.2", "198.51.100.1", "2001:db8:1:2::1", "2001:db8:1:ff::9"):
            client.get(signed(tmp_path, client="other"), headers={**READER_HEADERS, "X-Real-IP": address},
                       follow_redirects=False)
    # Two IPv4 readers, and one IPv6 reader: both addresses are in one /48.
    assert counts(tmp_path, counters) == {("other", READER): 3, ("other", READER_DAYS): 3}


@pytest.mark.parametrize(
    "headers",
    [
        {"User-Agent": "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)"},
        {"User-Agent": "Claude-User"},
        {"User-Agent": "curl/8.5.0"},
        {**READER_HEADERS, "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0)"},
        {**READER_HEADERS, "User-Agent": "Mozilla/5.0 HeadlessChrome/140.0"},
        {**READER_HEADERS, "User-Agent": "Opera/9.80 (Windows NT 6.1) Presto/2.12"},  # not Mozilla/
        {**READER_HEADERS, "Sec-Purpose": "prefetch;prerender"},
        {**READER_HEADERS, "Purpose": "prefetch"},
        {**READER_HEADERS, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
        {"User-Agent": CHROME},  # no Sec-Fetch headers
        {**READER_HEADERS, "Sec-Fetch-Dest": "iframe"},
        {**READER_HEADERS, "Sec-Fetch-Mode": "no-cors"},  # Dest document alone is not enough
        {**READER_HEADERS, "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
    ],
)
def test_programs_previews_and_prefetches_count_as_automated(tmp_path, counters, headers: dict[str, str]) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        assert client.get(signed(tmp_path), headers=headers, follow_redirects=False).status_code == 302
    assert counts(tmp_path, counters) == {("claude-ai", AUTOMATED): 1}


def test_a_preview_and_the_reader_both_count(tmp_path, counters) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        client.get(signed(tmp_path), headers={"User-Agent": "Slackbot 1.0"}, follow_redirects=False)
        client.get(signed(tmp_path), headers=READER_HEADERS, follow_redirects=False)
    assert counts(tmp_path, counters) == {
        ("claude-ai", AUTOMATED): 1, ("claude-ai", READER): 1, ("claude-ai", READER_DAYS): 1,
    }


def test_head_and_a_disabled_resolver(tmp_path, counters) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        client.head(signed(tmp_path), headers=READER_HEADERS, follow_redirects=False)
    assert counts(tmp_path, counters) == {}
    off_dir = tmp_path / "off"
    off_dir.mkdir()
    with make_client(FakeNode(), data_dir=str(off_dir)) as client:
        resp = client.get(GO, headers=READER_HEADERS, follow_redirects=False)
    # Off: links already handed out still redirect, and nothing is counted or written.
    assert resp.status_code == 302 and not any(off_dir.iterdir())


def test_one_reader_counts_at_most_the_daily_cap(tmp_path, counters, monkeypatch) -> None:
    monkeypatch.setattr(citations, "READER_DAY_MAX", 3)
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        paths = [signed(tmp_path, permlink=f"post-{i}") for i in range(6)]
        statuses = {client.get(p, headers=READER_HEADERS, follow_redirects=False).status_code for p in paths}
    assert statuses == {302}
    assert counts(tmp_path, counters) == {("claude-ai", READER): 3, ("claude-ai", READER_DAYS): 1}


def test_automated_clicks_have_their_own_daily_cap(tmp_path, counters, monkeypatch) -> None:
    monkeypatch.setattr(citations, "AUTOMATED_DAY_MAX", 2)
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        for i in range(4):
            client.get(signed(tmp_path, permlink=f"post-{i}"), headers={"User-Agent": "curl/8"}, follow_redirects=False)
        client.get(signed(tmp_path), headers=READER_HEADERS, follow_redirects=False)  # readers still count
    assert counts(tmp_path, counters) == {
        ("claude-ai", AUTOMATED): 2, ("claude-ai", READER): 1, ("claude-ai", READER_DAYS): 1,
    }


def test_reader_days_count_each_reader_once_a_day_per_client(monkeypatch) -> None:
    now = [datetime(2026, 12, 21, 12, tzinfo=UTC)]
    counter = ClickCounter(ClickStore(""), clock=lambda: now[0])
    for reader, permlink, client in [
        ("198.51.100.1", "p1", "claude-ai"), ("198.51.100.1", "p2", "claude-ai"),  # one reader-day
        ("198.51.100.1", "p3", "cursor"),  # another client: its own reader-day
        ("198.51.100.2", "p1", "claude-ai"),
    ]:
        counter.record(reader, "alice", permlink, client, READER)
    now[0] = datetime(2026, 12, 22, 12, tzinfo=UTC)
    counter.record("198.51.100.1", "alice", "p1", "claude-ai", READER)  # a new day
    counter.flush()
    rows = {(day, client, kind): n for day, client, kind, n in counter.store.rows(date(2000, 1, 1))}
    assert rows[("2026-12-21", "claude-ai", READER_DAYS)] == 2 and rows[("2026-12-21", "claude-ai", READER)] == 3
    assert rows[("2026-12-21", "cursor", READER_DAYS)] == 1 and rows[("2026-12-22", "claude-ai", READER_DAYS)] == 1


def test_the_day_memory_caps_and_resets(monkeypatch) -> None:
    monkeypatch.setattr(citations, "DEDUPE_MAX", 2)
    now = [datetime(2026, 12, 21, 23, 0, tzinfo=UTC)]
    counter = ClickCounter(ClickStore(""), clock=lambda: now[0])
    assert [counter.admit(f"198.51.100.{i}", "a", "p", READER) is not None for i in range(3)] == [True, True, False]
    # Full: new readers are not remembered either, and no address is kept as a key.
    assert len(counter._per_reader) == 2
    assert all(isinstance(k, bytes) and b"198.51" not in k for k in counter._per_reader)
    now[0] = datetime(2026, 12, 22, 0, 5, tzinfo=UTC)
    assert counter.admit("198.51.100.1", "a", "p", READER) == date(2026, 12, 22)


def test_a_short_key_file_is_replaced_and_kept(tmp_path) -> None:
    (tmp_path / KEY_NAME).write_bytes(b"")  # a write cut short
    key = citations.load_key(str(tmp_path))
    assert len(key) == 32 and citations.load_key(str(tmp_path)) == key
    assert not [p for p in tmp_path.iterdir() if p.name != KEY_NAME]  # no temporary file left


def test_a_new_key_leaves_no_temporary_file(tmp_path) -> None:
    key = citations.load_key(str(tmp_path))
    assert [p.name for p in tmp_path.iterdir()] == [KEY_NAME] and (tmp_path / KEY_NAME).read_bytes() == key


def test_without_hard_links_the_key_is_still_kept(tmp_path, monkeypatch) -> None:
    def no_link(src, dst):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(citations.os, "link", no_link)
    key = citations.load_key(str(tmp_path))
    assert citations.load_key(str(tmp_path)) == key and [p.name for p in tmp_path.iterdir()] == [KEY_NAME]


def test_a_key_path_that_never_settles_falls_back_without_crashing(tmp_path, monkeypatch, caplog) -> None:
    def taken(src, dst):  # e.g. a dangling link: not readable, and linking onto it fails
        raise FileExistsError(17, "File exists")

    monkeypatch.setattr(citations.os, "link", taken)
    assert len(citations.load_key(str(tmp_path))) == 32
    assert "keeps changing" in caplog.text and not list(tmp_path.iterdir())


def test_a_short_key_replaced_by_another_process_is_kept(tmp_path, monkeypatch) -> None:
    (tmp_path / KEY_NAME).write_bytes(b"abc")
    real_fsync = citations.os.fsync

    def racing_fsync(fd):  # another process puts its key in place while this one writes
        real_fsync(fd)
        (tmp_path / KEY_NAME).write_bytes(b"k" * 32)

    monkeypatch.setattr(citations.os, "fsync", racing_fsync)
    assert citations.load_key(str(tmp_path)) == b"k" * 32
    assert (tmp_path / KEY_NAME).read_bytes() == b"k" * 32


def test_go_warns_once_when_the_proxy_sends_no_address(tmp_path, caplog) -> None:
    on = {"resolver_url": RESOLVER, "data_dir": str(tmp_path), "trusted_proxies": ("203.0.113.5",)}
    with make_client(FakeNode(), **on) as client:
        for _ in range(3):
            client.get(signed(tmp_path), headers=READER_HEADERS, follow_redirects=False)
    assert caplog.text.count("all clicks count as one reader") == 1


def test_the_first_key_placed_wins(tmp_path, monkeypatch) -> None:
    real_link = citations.os.link

    def racing_link(src, dst):  # another process places its key between the check and the link
        (tmp_path / KEY_NAME).write_bytes(b"k" * 32)
        real_link(src, dst)

    monkeypatch.setattr(citations.os, "link", racing_link)
    assert citations.load_key(str(tmp_path)) == b"k" * 32


def test_a_failed_write_is_logged_not_raised(caplog) -> None:
    store = ClickStore("")
    store.close()  # every write now fails
    counter = ClickCounter(store)
    assert counter.record("198.51.100.1", "a", "p", "other", READER) is True
    counter.flush()
    assert "could not store a click" in caplog.text


def test_an_unusable_directory_falls_back_to_memory(tmp_path, caplog) -> None:
    afile = tmp_path / "not-a-dir"
    afile.write_text("x")
    store = open_store(str(afile))
    assert store.path == ":memory:" and "counting in memory only" in caplog.text
    assert len(load_key(str(afile))) == 32  # a process key, logged
    assert "cannot keep resolver.key" in caplog.text


def test_resolver_checks_signatures() -> None:
    resolver = Resolver("https://hive.blog", RESOLVER, "")
    link = resolver.links("cursor").counted("alice", "a-post")
    sig = link.rsplit("s=", 1)[1]
    assert resolver.signed("alice", "a-post", "cursor", sig)
    assert not resolver.signed("alice", "a-post", "claude-ai", sig)
    assert not resolver.signed("alice", "a-post", "unknown", sig)
    assert not Resolver("https://hive.blog", "", "").signed("alice", "a-post", "cursor", sig)


def test_counts_survive_a_restart_and_read_by_week(tmp_path, capsys, monkeypatch) -> None:
    store = ClickStore(str(tmp_path))
    for day, client, kind in [
        (date(2026, 12, 21), "claude-ai", READER),  # Monday
        (date(2026, 12, 27), "claude-ai", READER),  # Sunday, same week
        (date(2026, 12, 27), "cursor", AUTOMATED),
        (date(2026, 12, 28), "claude-ai", READER),  # next week
    ]:
        store.add(day, client, kind)
    store.close()
    reopened = ClickStore(str(tmp_path), read_only=True)
    weeks = weekly(reopened.rows(date(2026, 12, 1)))
    with pytest.raises(Exception, match="readonly"):
        reopened.add(date(2026, 12, 29), "cursor", READER)
    reopened.close()
    assert [(w["week"], w[READER], w[AUTOMATED]) for w in weeks] == [("2026-W52", 2, 1), ("2026-W53", 1, 0)]
    assert weeks[0]["by_client"] == {"claude-ai": {READER: 2, AUTOMATED: 0}, "cursor": {READER: 0, AUTOMATED: 1}}
    assert weeks[0]["from"] == "2026-12-21" and weeks[0]["to"] == "2026-12-27"

    monkeypatch.setenv("HAF_AI_DATA_DIR", str(tmp_path))
    citations.main(["--weeks", "520"])
    printed = json.loads(capsys.readouterr().out)
    assert [w["week"] for w in printed] == ["2026-W52", "2026-W53"]


def test_the_report_needs_a_store(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HAF_AI_DATA_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="no click counted yet, or the directory is not writable"):
        citations.main([])
    monkeypatch.delenv("HAF_AI_DATA_DIR")
    with pytest.raises(SystemExit, match="HAF_AI_DATA_DIR is unset"):
        citations.main([])


def test_classify_ignores_header_case() -> None:
    lower = {k.lower(): v for k, v in READER_HEADERS.items()}
    assert classify("GET", lower) == READER
    assert classify("HEAD", lower) is None


def test_go_stays_out_of_the_access_log() -> None:
    import logging

    from haf_ai.__main__ import _NoResolverClicks

    def record(path: str) -> logging.LogRecord:
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("10.0.0.2:1", "GET", path, "1.1", 302), None)

    assert not _NoResolverClicks().filter(record("/go/@alice/a-post?c=x&s=y"))
    assert not _NoResolverClicks().filter(record("/%67o/@alice/a-post"))  # same route, encoded
    assert _NoResolverClicks().filter(record("/mcp"))
